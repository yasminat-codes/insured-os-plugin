"""Content checks: sensitive data, banned claims, income claims, IUL wording,
tax and legal advice, carrier names.

Two kinds of finding:
- Fixable ones come with a deterministic rewrite (redact a number, swap a
  banned phrase). Their severity is "fixed" and the agent sees the change.
- Judgement ones ("warn" or "blocked") carry a fix hint. The
  compliance-reviewer agent does the careful rewrite in the agent's voice.

Everything here is pure text work: no files, no clock.
This is not legal advice.
"""

import re
from typing import Callable, Dict, List, Optional, Tuple

from .rules import STATE_NAMES

REDACTED = "[removed for privacy]"

ONE_TO_ONE = {"sms", "email", "whatsapp", "voicemail", "call", "linkedin"}
AUDIENCE = {"post", "ad", "page", "form"}

# ---------------------------------------------------------------- helpers


def _finding(code: str, severity: str, message: str, fix: str = "", found: str = "") -> dict:
    f = {"code": code, "severity": severity, "message": message, "fix": fix}
    if found:
        f["found"] = found
    return f


def _match_case(src: str, repl: str) -> str:
    if src[:1].isupper() and repl[:1].islower():
        return repl[:1].upper() + repl[1:]
    return repl


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _luhn_ok(num: str) -> bool:
    total, alt = 0, False
    for ch in reversed(num):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


_LICENSE_CONTEXT = re.compile(r"(licen[cs]e|\blic\.?|\bnpn|producer|agent\s*(?:#|no|number))[^.\n]{0,20}$", re.I)


def _is_agent_license_context(text: str, start: int) -> bool:
    """True when a number sits right after "license", "Lic.", "NPN" and so on.

    Agent license numbers and NPNs are public and California wants them shown,
    so we never redact them.
    """
    before = text[max(0, start - 30):start]
    if re.search(r"driver'?s?\s+licen[cs]e[^.\n]{0,20}$", before, re.I):
        return False
    return bool(_LICENSE_CONTEXT.search(before))


# A state (code or name) followed by a number in brackets, or after "license", "lic." or "#", is a license
# number: "licensed in PA (PA-900001) and NJ (NJ-900002)", "CA License #0Z99999", "Pennsylvania lic. 900001".
# License numbers are public and often required, so they're never flagged. State codes are matched in capitals
# only, so "in (", "or #" and "me (" don't count.
_STATE_CODE_RE = r"\b(?:" + "|".join(sorted(STATE_NAMES)) + r")\b"
_STATE_NAME_RE = r"(?i:\b(?:" + "|".join(sorted(
    {re.sub(r"^the\s+", "", n).replace(" ", r"\s+") for n in STATE_NAMES.values()} | {r"district\s+of\s+columbia"},
    key=len, reverse=True)) + r")\b)"
_STATE_LICENSE_BEFORE = re.compile(
    r"(?:" + _STATE_CODE_RE + "|" + _STATE_NAME_RE + r")[ \t]*"
    r"(?:[(\[][ \t]*"
    r"|(?i:licen[cs]e|lic\b\.?)(?:[ \t]*(?i:no\b\.?|number|num\b|#))?[ \t]*[#:]?[ \t]*[(\[]?[ \t]*"
    r"|#[ \t]*)$")
_STATE_PREFIXED = re.compile(r"(?:" + "|".join(sorted(STATE_NAMES)) + r")-?\d")
_LICENSE_WORD = re.compile(r"\blicen[cs](?:e|ed|es|ing)\b|\blic\b\.?|\bnpn\b", re.I)


def _is_state_license(text: str, start: int) -> bool:
    """True when a number is a state's license number: right after a state and a bracket, "license", "lic." or "#"
    ("PA (PA-900001)", "CA License #0Z99999"), or shaped like one ("NJ-900002") in a line that talks about a license.
    Only for numbers that look like a policy number with no label; labeled policy, account and ID numbers, SSNs and
    card numbers are never let through by this."""
    before = text[max(0, start - 60):start]
    if re.search(r"driver'?s?\s+licen[cs]e[^.\n]{0,40}$", before, re.I):
        return False
    m_before = _STATE_LICENSE_BEFORE.search(before)
    if m_before:
        if not re.search(r"[(\[][ \t]*$", m_before.group(0)) or re.search(r"(?i:licen|lic\b|#)", m_before.group(0)):
            return True
        # A bare bracket after a state ("PA (...)") only counts when the line talks about a license,
        # or the number carries that same state's code ("PA (PA-900001)"). "PA (TL-48213377)" stays flagged.
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", start)
        line = text[max(line_start, start - 160):(len(text) if line_end < 0 else line_end)]
        state = re.match(r"\s*([A-Za-z ]+?)[ \t]*[(\[]", m_before.group(0))
        code = (state.group(1).strip().upper() if state else "")
        if _LICENSE_WORD.search(line) and not re.search(r"driver'?s?\s+licen[cs]e", line, re.I):
            return True
        if code and len(code) == 2 and text[start:start + 2].upper() == code:
            return True
        return False
    if _STATE_PREFIXED.match(text, start):
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", start)
        line = text[max(line_start, start - 160):(len(text) if line_end < 0 else line_end)]
        return bool(_LICENSE_WORD.search(line)) and not re.search(r"driver'?s?\s+licen[cs]e", line, re.I)
    return False


# ---------------------------------------------------------------- sensitive data

_ID_LABELS = [
    ("an SSN", r"\b(?:ssn|ss\s*#|social\s+security(?:\s+(?:number|no\.?|#|num))?)"),
    ("a policy number", r"\b(?:policy|contract|certificate|cert)\s*(?:number|no\.?|num|#)"),
    ("a bank number", r"\b(?:routing|aba|bank\s+account|checking(?:\s+account)?|savings(?:\s+account)?|account|acct)\s*(?:number|no\.?|num|#)?"),
    ("a card number", r"\b(?:credit|debit)\s+card(?:\s+(?:number|no\.?|#))?"),
    ("an ID number", r"\b(?:member\s*(?:id|number|#|card(?:\s+(?:number|no\.?|#))?)|id\s+card(?:\s+(?:number|no\.?|#))?"
                     r"|insurance\s+id(?:\s+(?:card|number|no\.?|#))*|medicare(?:\s+(?:id|number|no\.?|#|card(?:\s+number)?))?|medicaid(?:\s+(?:id|number|no\.?|#))?|mbi"
                     r"|driver'?s?\s+licen[cs]e(?:\s+(?:number|no\.?|#))?|\bdl\s*(?:#|no\.?|number)|passport(?:\s+(?:number|no\.?|#))?"
                     r"|state\s+id(?:\s+(?:number|no\.?|#))?|green\s+card(?:\s+(?:number|no\.?|#))?|a-number|alien\s+(?:number|no\.?|#)"
                     r"|itin|ein|tax\s*id(?:\s+(?:number|no\.?|#))?|taxpayer\s+id(?:\s+(?:number|no\.?|#))?)"),
]
_ID_VALUE = re.compile(
    r"(?P<sep>[\s:#=\-]*(?:is|was|of|reads)?[\s:#=\-]*)"
    r"(?P<val>[A-Za-z]{0,4}[\- ]?\d[\d\- ./]{2,28}\d[A-Za-z]{0,3}|[A-Za-z0-9]{2,6}[-./][A-Za-z0-9]{2,6}[-./][A-Za-z0-9]{2,6})",
)

_SSN = re.compile(r"(?<![\d\-./])\d{3}([- ./])\d{2}\1\d{4}(?![\d\-]|[./]\d)")
_NINE = re.compile(r"(?<![\d\-./,$])\d{9}(?![\d\-]|[.,]\d)")
_LONG = re.compile(r"(?<![\d\-./,$])\d{12,19}(?![\d\-]|[.,]\d)")
_CARD = re.compile(r"(?<![\d-])(?:\d{4}[- ]){3}\d{1,7}(?![\d-])")
# Nine digits written as words ("one two three, four five, six seven eight nine"): an SSN said out loud and typed up.
# Exactly nine: ten spoken digits is usually a phone number, which is fine to send.
_DIGIT_WORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)"
_SPOKEN_NINE = re.compile(r"(?<![\w-])" + _DIGIT_WORD + r"(?:[\s,\-]+" + _DIGIT_WORD + r"){8}(?![\s,\-]*" + _DIGIT_WORD + r"\b)(?![\w-])", re.I)
_SPOKEN_BEFORE = re.compile(r"(?<![\w-])" + _DIGIT_WORD + r"[\s,\-]+$", re.I)  # a tenth word in front
_MBI = re.compile(r"\b[1-9][AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d-?[AC-HJKMNP-RT-Y][AC-HJKMNP-RT-Y0-9]\d-?[AC-HJKMNP-RT-Y]{2}\d{2}\b")
_ALNUM_POLICY = re.compile(r"\b(?!ICC)[A-Z]{1,4}-?\d{6,12}\b")
_POLICY_WORD = re.compile(r"\bpolicy\s*(?:number|no\.|#)", re.I)
# The value may be written in groups ("TL-4821-3377", "TL 4821 3377"; review round 2): letters, then digit groups
# split by single dashes or spaces, six digits or more in all (checked in scan_sensitive).
_BARE_POLICY = re.compile(r"(?P<lead>\b(?:policy|contract|certificate)\s*[:#]?\s*)"
                          r"(?P<val>(?<![\w$])(?:(?!(?:of|for|is|at|in|on|to|by|was|has|the|and|with|from|pays?|worth|over|up|near|like|due|no)\b)"
                          r"[A-Za-z]{1,4}[-\s]?\d+(?:[-\s]\d+)*|\d{6,15})(?![\w,.]\d|[\w-]))", re.I)


def scan_sensitive(text: str, channel: str) -> Tuple[str, List[dict]]:
    """Redact SSNs, policy, bank, card and ID numbers. Returns (text, findings)."""
    findings: List[dict] = []
    if not text:
        return text, findings
    out = text
    kinds_removed: List[str] = []

    # 1. Labeled numbers: "policy number UL12345678", "routing # 021000021".
    for kind, label in _ID_LABELS:
        pattern = re.compile(label + _ID_VALUE.pattern, re.I)

        def _sub(m, kind=kind):
            val = m.group("val")
            if len(_digits(val)) < 5:
                return m.group(0)  # "ending in 4321" style partials are fine
            if kind == "an ID number" and _is_agent_license_context(m.string, m.start("val")) and "driver" not in m.group(0).lower():
                return m.group(0)
            kinds_removed.append(kind)
            label_part = m.group(0)[: m.start("val") - m.start(0)]
            return label_part + REDACTED

        out = pattern.sub(_sub, out)

    # 1b. "policy TL-48213377", "contract: AN-55512345": the word policy (or contract or
    # certificate) right before something shaped like a policy number counts as a label.
    # Only a policy-shaped value counts, so "a policy of 250,000" or "policy 2026" stay.
    # The number goes and the word stays, so it still reads well: "your policy is approved".
    def _sub_bare(m):
        if len(_digits(m.group("val"))) < 6:
            return m.group(0)  # "policy 2026", "policy A 12": not a policy number
        kinds_removed.append("a policy number")
        return m.group("lead").rstrip(" \t:#")  # what follows starts with a space or a mark

    out = _BARE_POLICY.sub(_sub_bare, out)

    # 2. Unlabeled patterns.
    def _sub_kind(kind: str, check: Optional[Callable[[re.Match], bool]] = None):
        def inner(m):
            if _is_agent_license_context(m.string, m.start()):
                return m.group(0)
            if check and not check(m):
                return m.group(0)
            kinds_removed.append(kind)
            return REDACTED
        return inner

    out = _SSN.sub(_sub_kind("an SSN"), out)
    out = _CARD.sub(_sub_kind("a card number", lambda m: 13 <= len(_digits(m.group(0))) <= 19 and _luhn_ok(_digits(m.group(0)))), out)
    out = _LONG.sub(_sub_kind("an account or policy number"), out)
    out = _NINE.sub(_sub_kind("a nine-digit number that could be an SSN or routing number"), out)
    out = _MBI.sub(_sub_kind("a Medicare number"), out)
    out = _SPOKEN_NINE.sub(_sub_kind("a nine-digit number written in words that could be an SSN",
                                     lambda m: not _SPOKEN_BEFORE.search(m.string[:m.start()])), out)

    if kinds_removed:
        uniq = sorted(set(kinds_removed))
        findings.append(_finding(
            "SENSITIVE_DATA", "fixed",
            "I took out " + _join(uniq) + ". Numbers like that can't go in " + _a(_channel_word(channel)) + ", even to the client.",
            "If they need the number, read it to them on a call or point them to their carrier portal.",
        ))

    # 3. Things that look like a policy number but have no label: warn.
    leftovers = [m.group(0) for m in _ALNUM_POLICY.finditer(out)
                 if not _is_agent_license_context(out, m.start()) and not _is_state_license(out, m.start())]
    if leftovers:
        findings.append(_finding(
            "SENSITIVE_DATA", "warn",
            "This looks like it could be a policy or account number: " + ", ".join(sorted(set(leftovers))[:3]) + ".",
            "If it is, take it out. If it's a form number or product code, you're fine.",
            found=leftovers[0],
        ))

    # 4. The words "policy number" in a one-to-one message.
    if channel in ONE_TO_ONE and _POLICY_WORD.search(out) and REDACTED not in out:
        findings.append(_finding(
            "SENSITIVE_DATA", "warn",
            "This mentions a policy number. The number itself can't go in " + _a(_channel_word(channel)) + ", and asking for it here invites them to text it back.",
            "Say you'll go over it on a call, or point them to the carrier's app or portal.",
        ))
    return out, findings


def _join(items: List[str]) -> str:
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _a(word: str) -> str:
    """"email" -> "an email", "text" -> "a text". Plain a/an by the first letter's sound."""
    w = str(word or "").strip()
    if not w:
        return w
    return ("an " if w[0].lower() in "aeio" or w.lower().startswith(("hour", "honest")) else "a ") + w


def _channel_word(channel: str) -> str:
    return {"sms": "text", "email": "email", "whatsapp": "WhatsApp message", "voicemail": "voicemail",
            "post": "post", "ad": "ad", "page": "web page", "form": "form", "linkedin": "LinkedIn message",
            "call": "call script"}.get(channel, "message")


# ---------------------------------------------------------------- health details

MEDICATIONS = [
    "metformin", "insulin", "glipizide", "glyburide", "januvia", "jardiance", "farxiga", "trulicity", "ozempic", "wegovy",
    "semaglutide", "mounjaro", "zepbound", "tirzepatide", "victoza", "lantus", "humalog", "lisinopril", "losartan",
    "amlodipine", "metoprolol", "carvedilol", "atenolol", "hydrochlorothiazide", "furosemide", "lasix", "spironolactone",
    "valsartan", "entresto", "digoxin", "nitroglycerin", "atorvastatin", "lipitor", "simvastatin", "rosuvastatin",
    "crestor", "pravastatin", "statins?", "warfarin", "coumadin", "eliquis", "apixaban", "xarelto", "rivaroxaban",
    "plavix", "clopidogrel", "levothyroxine", "synthroid", "omeprazole", "prilosec", "pantoprazole", "gabapentin",
    "lyrica", "sertraline", "zoloft", "fluoxetine", "prozac", "escitalopram", "lexapro", "citalopram", "paroxetine",
    "bupropion", "wellbutrin", "trazodone", "duloxetine", "cymbalta", "venlafaxine", "effexor", "alprazolam", "xanax",
    "lorazepam", "ativan", "clonazepam", "klonopin", "diazepam", "valium", "oxycodone", "hydrocodone", "percocet",
    "vicodin", "tramadol", "morphine", "methadone", "suboxone", "buprenorphine", "naltrexone", "prednisone",
    "albuterol", "advair", "symbicort", "spiriva", "montelukast", "singulair", "humira", "enbrel", "methotrexate",
    "keytruda", "tamoxifen", "letrozole", "anastrozole", "lithium", "seroquel", "quetiapine", "abilify",
    "aripiprazole", "risperdal", "risperidone", "olanzapine", "zyprexa", "lamotrigine", "lamictal", "depakote",
    "adderall", "ritalin", "vyvanse", "donepezil", "aricept", "memantine", "truvada", "biktarvy", "descovy",
    "allopurinol", "colchicine",
]
CONDITIONS = [
    "diabetes", "diabetic", "pre-?diabetes", "a1c", "blood sugar", "high blood pressure", "hypertension",
    "high cholesterol", "copd", "emphysema", "asthma", "cancer", "chemo(?:therapy)?", "radiation treatment", "tumou?r",
    "leukemia", "lymphoma", "melanoma", "heart attack", "heart disease", "heart failure", "cardiac", "a-?fib",
    "atrial fibrillation", "stents?", "bypass surgery", "had a stroke", "dementia", "alzheimer'?s",
    "parkinson'?s", "multiple sclerosis", "epilepsy", "seizures?", "hiv", "hepatitis", "kidney disease",
    "kidney failure", "dialysis", "liver disease", "cirrhosis", "sleep apnea", "bipolar", "schizophreni[ac]",
    "depression", "ptsd", "substance abuse", "alcoholism", "rehab", "overdose", "pregnan(?:t|cy)", "miscarriage",
    "lupus", "crohn'?s", "neuropathy", "amputation", "oxygen tank", "on oxygen", "transplant", "obesity",
    "morbidly obese", "nicotine test", "positive for nicotine",
    # added in review round 1
    "strokes?", "surger(?:y|ies)", "hospitali[sz](?:ed|ation)", "hospital\\s+stays?", "oxygen", "bmi", "cholesterol",
    "bloodwork", "blood\\s+work", "smok(?:e|es|er|ers|ing)(?!\\s+(?:detectors?|alarms?))", "non-?smok(?:er|ing)", "tobacco",
    "paramed(?:ical)?", "anxiety\\s+(?:meds|medications?|disorder|attacks?)", "liver\\s+enzymes",
    # added in review round 2
    "heart\\s+(?:conditions?|problems?|issues?|trouble|surgery)", "survivors?\\s+of\\s+(?:cancer|a\\s+stroke|a\\s+heart\\s+attack)",
    # added for case-tracker (review 2026-11-22): a medical specialist names a condition just as surely
    "cardiologists?", "oncologists?", "neurologists?", "nephrologists?", "endocrinologists?", "pulmonologists?",
    "urologists?", "rheumatologists?", "gastroenterologists?", "hematologists?", "psychiatrists?",
]
HEALTH_PHRASES = [
    # added for case-tracker (review 2026-11-22), unambiguous anywhere: someone's own blood test. Exams, a
    # doctor's office and decision dates are left to case-tracker's own check, where the case is known ("no
    # medical exam" is a product feature; a licensing exam isn't health).
    r"\b(?:your|his|her|their)\s+blood\s+(?:tests?|draws?|panels?|work)\b",
    r"diagnosed\s+with", r"your\s+(?:lab|test|blood|exam|paramed)\s+results?", r"medical\s+records?", r"\baps\b",
    r"your\s+(?:prescriptions?|medications?|meds)", r"your\s+doctor\s+(?:said|says|told)", r"health\s+history",
    r"your\s+(?:\w+\s+){0,2}?(?:surgery|surgeries|diagnosis|condition|treatment|meds|medications?)\b",
    r"\b(?:your|the|his|her)\s+labs?\b", r"\blabs?\s+(?:came\s+back|results?|showed|work)\b",
    r"\brated\s+(?:\w+\s+){0,2}table\b", r"\btable\s+(?:rating|rated)\b",
    r"\b(?:your|his|her)\s+weight\b", r"\b(?:for|because\s+of|due\s+to)\s+(?:your\s+|his\s+|her\s+)?weight\b",
    # review round 2: "her heart condition", "his illness"
    r"\b(?:his|her)\s+(?:\w+\s+){0,2}?(?:condition|conditions|diagnosis|illness|disease|surgery|surgeries|treatment|meds|medications?)\b",
    r"\b(?:(?-i:MRI|MRIs|mri|mris)|(?:CT|CAT|PET)\s+scans?|x[ -]?rays?|ultrasounds?|biops(?:y|ies)|"
    r"EKG|ECG|colonoscop(?:y|ies)|mammograms?|blood\s*work|blood\s+tests?|lab\s+work|"
    r"(?:scan|test|lab|exam)\s+results?)\b",
]
_HEALTH_RE = re.compile(
    r"\b(?:" + "|".join(MEDICATIONS + CONDITIONS) + r")\b|" + "|".join(HEALTH_PHRASES), re.I,
)
_CLIENT_STORY = re.compile(r"\b(?:my|a|one\s+of\s+my|our)\s+clients?\b|\bclient\s+(?:story|of\s+mine)\b|\bmy\s+customer\b", re.I)


# Capitalized words that aren't people's names, so "Final Expense" or "Heart Month" isn't read as a name.
_NOT_NAMES = {"a", "an"} | set("""
the and my our your their his her its this that these those one some every all any no not new old
i we you he she they it me us them who what when where why how hi hey hello dear thanks thank happy
client clients customer story stories case study update news good great real true meet
final expense expenses life insurance term whole universal indexed variable annuity annuities policy policies
plan plans coverage covered quote quotes free call text email book today tomorrow now get got join learn
medicare medicaid advantage supplement social security senior seniors veteran veterans family families
heart disease cancer breast lung prostate awareness month week day year health care wellness
mother mothers father fathers thanksgiving christmas easter holiday holidays open enrollment season
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday
north south east west rhode island carolina dakota virginia hampshire jersey mexico york
mutual omaha lincoln heritage financial benefit benefits assurance national bankers royal neighbors
foresters americo aetna humana cigna prudential transamerica corebridge protective pacific nationwide
allianz guaranty fidelity american amicable gerber colonial penn globe united home liberty bankers
group company agency agent agents team inc llc co corp state states america usa us god lord
at in on for with from by to of if as so but or nor yet because since after before while during about
congrats congratulations welcome proud shout please call ask see read watch did does do is are was were
""".split())
_NAME_PAIR = re.compile(r"\b([A-Z][a-z]+(?:-[A-Z][a-z]+)?)\s+([A-Z][a-z]+(?:-[A-Z][a-z]+)?)\b")
_NAME_AGE = re.compile(r"\b([A-Z][a-z]{2,}),\s*(?:age\s+|aged\s+)?\d{1,3}\s*[,)]")
# Review round 2: "Mrs. Garcia", "Dr. Patel" is a person.
_NAME_TITLE = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Mx|Dr)\.?\s+([A-Z][a-z]+(?:-[A-Z][a-z]+)?)\b")
# One first name, when the words around it say it's a person: "my neighbor Bob", "congrats to Linda",
# "Bob, a cancer survivor,". A capitalized word on its own is too often a brand or a place to count by itself.
_RELATION = (r"neighbou?r|friend|client|customer|mom|mother|dad|father|husband|wife|son|daughter|sister|brother|aunt|uncle|"
             r"cousin|niece|nephew|grandma|grandpa|grandmother|grandfather|granddaughter|grandson|coworker|co-worker|"
             r"colleague|buddy|boss|partner|fianc[eé]e?|member|policyholder|patient")
_NAME_CUE_BEFORE = re.compile(r"(?:\b(?:my|our|a|your)\s+(?:\w+\s+)?(?:" + _RELATION + r")|\bcongrat(?:s|ulations)\s+to|"
                              r"\bshout[- ]?outs?\s+to|\bthanks?\s+to|\bthank\s+you|\bmeet|\bwelcome|\bproud\s+of|\bhappy\s+for)"
                              r",?\s+$", re.I)
_SINGLE_NAME = re.compile(r"\b[A-Z][a-z]{1,}(?:-[A-Z][a-z]+)?\b")
_NAME_APPOSITIVE = re.compile(r"^,\s*(?:an?\s|who\b|age\b|aged\b|\d)")
_STATE_WORDS = {w.lower() for n in STATE_NAMES.values() for w in n.split()}


def named_people(text: str, names=None) -> List[str]:
    """Names of people in a post, ad or page: a capitalized first and last name ("Rosa Delgado"), a name
    with an age ("Rosa, 72,"), or any name from the agent's own records ("Rosa")."""
    found: List[str] = []
    if not text:
        return found
    for m in _NAME_PAIR.finditer(text):
        a, b = m.group(1), m.group(2)
        if a.lower() in _NOT_NAMES or b.lower() in _NOT_NAMES or _HEALTH_RE.search(m.group(0)):
            continue
        found.append(m.group(0))
    for m in _NAME_AGE.finditer(text):
        if m.group(1).lower() not in _NOT_NAMES and not _HEALTH_RE.search(m.group(1)):
            found.append(m.group(1))
    for m in _NAME_TITLE.finditer(text):
        if m.group(1).lower() not in _NOT_NAMES:
            found.append(m.group(0))
    for m in _SINGLE_NAME.finditer(text):
        word = m.group(0)
        if word.lower() in _NOT_NAMES or word.lower() in _STATE_WORDS or _HEALTH_RE.search(word):
            continue
        before = text[max(0, m.start() - 40):m.start()]
        if _NAME_CUE_BEFORE.search(before) or _NAME_APPOSITIVE.match(text[m.end():m.end() + 12]):
            found.append(word)
    for n in names or []:
        n = str(n or "").strip()
        if len(n) >= 3 and n.lower() not in _NOT_NAMES and re.search(r"\b" + re.escape(n) + r"\b", text):
            found.append(n)
    return list(dict.fromkeys(found))


_ABOUT_ONE_PERSON = re.compile(r"\b(?:his|her)\b(?:\W+\w+){0,2}?\W+(?:" + "|".join(MEDICATIONS + CONDITIONS) + r")\b"
                               r"|\b(?:" + "|".join(MEDICATIONS + CONDITIONS) + r")\b(?:\W+\w+){0,2}?\W+(?:survivor|patient|fighter|warrior)\b"
                               r"|\b(?:his|her)\s+(?:\w+\s+){0,2}?(?:condition|conditions|diagnosis|illness|disease|surgery|surgeries|treatment|meds|medications?)\b",
                               re.I)


def scan_health(text: str, channel: str, names=None, story_ok: bool = False) -> List[dict]:
    """Health details. In a message to one person they're blocked (a call script warns). In a post, ad, page
    or form, health details about a named person are blocked, and a client story with health details is
    blocked until the agent confirms the client's written permission (then it's a warn)."""
    if not text:
        return []
    hits = sorted({m.group(0).lower() for m in _HEALTH_RE.finditer(text)})
    if not hits:
        return []
    if channel in ONE_TO_ONE:
        if channel == "call":
            return [_finding("SENSITIVE_DATA", "warn",
                             "This call script mentions health details (" + ", ".join(hits[:3]) + "). Fine to talk about live with the client, never on a voicemail or with anyone else on the line.",
                             "Confirm you're talking to the client before you bring it up.")]
        return [_finding(
            "SENSITIVE_DATA", "blocked",
            "This has health details (" + ", ".join(hits[:3]) + "). Health details can't go in " + _a(_channel_word(channel)) + ", even to the client.",
            "Take the health part out and ask for a quick call instead, for example: \"I have an update on your application. When's a good time to talk?\"",
            found=hits[0],
        )]
    named = named_people(text, names)
    if not named:
        # A health detail tied to one person by "his" or "her" with no name ("approved even with her heart
        # condition"): still someone's story, so it needs their written permission (review round 2).
        about = _ABOUT_ONE_PERSON.search(text)
        if about:
            if story_ok:
                return [_finding(
                    "SENSITIVE_DATA", "warn",
                    "This shares one person's health details (" + ", ".join(hits[:3]) + ").",
                    "You said you have their written permission. Still leave out names, faces and health details where you can.",
                )]
            return [_finding(
                "SENSITIVE_DATA", "blocked",
                "This shares one person's health details (\"" + about.group(0).strip() + "\"). Telling someone's health story "
                "publicly needs their written permission first.",
                "Take the health details out. Or, if they gave you written permission to share their story, tell me and check it again. "
                "Even then, leave out their name and face.",
                found=about.group(0).strip(),
            )]
    if named:
        return [_finding(
            "SENSITIVE_DATA", "blocked",
            "This names someone (" + ", ".join(named[:2]) + ") and shares health details (" + ", ".join(hits[:3]) + "). "
            "Health details about a real person can't go in " + _a(_channel_word(channel)) + ", even with their okay.",
            "Take the health details out. If it's a client story, leave out their name and anything else that points to them, "
            "and keep it to what the coverage did for the family.",
            found=named[0],
        )]
    if _CLIENT_STORY.search(text):
        if story_ok:
            return [_finding(
                "SENSITIVE_DATA", "warn",
                "This tells a client's story with health details (" + ", ".join(hits[:3]) + ").",
                "You said you have their written permission. Still leave out names, faces and health details where you can.",
            )]
        return [_finding(
            "SENSITIVE_DATA", "blocked",
            "This tells a client's story with health details (" + ", ".join(hits[:3]) + "). That needs the client's written permission first.",
            "Take the health details out. Or, if the client gave you written permission to share their story, tell me and check it again. "
            "Even then, leave out their name and face.",
        )]
    return []


def drop_health(text: str, channel: str) -> str:
    """For a message to one person: take out each clause that carries a health detail.

    Used for the suggestion that comes with a blocked result. The check runs
    again on what's left, so the suggestion is only called safe when it's clean.
    """
    if not text or channel not in ONE_TO_ONE or channel == "call":
        return text
    return drop_matches(text, lambda t: _HEALTH_RE.search(t))


# ---------------------------------------------------------------- claims with fixed rewrites


class Rule:
    """One wording rule.

    repl is the safer wording (a string, or a function of the match that
    returns one, so the words can follow the sentence's own grammar), or
    None when there's no safe rewrite. skip(match) -> True leaves a match
    alone (for example "rates go up at your birthday", which is true).
    channels limits the rule to some channels (None means all). drop=True takes the
    whole clause out instead of rewording it (a reworded reassurance is still a
    reassurance); repl is then used only when the claim is all there is.
    """

    def __init__(self, code: str, pattern: str, repl, message: str, fix: str = "",
                 severity: Optional[str] = None, context: Optional[str] = None,
                 skip: Optional[Callable[["re.Match"], bool]] = None, channels: Optional[set] = None,
                 drop: bool = False):
        self.code = code
        self.drop = drop  # take the clause out (repl is only the fallback when nothing would be left)
        self.re = re.compile(pattern, re.I)
        self.repl = repl
        self.message = message
        self.fix = fix
        self.severity = severity or ("fixed" if repl is not None else "warn")
        self.context = context  # None, "recruiting" or "iul"
        self.skip = skip
        self.channels = channels

    def hits(self, m: "re.Match") -> bool:
        return not (self.skip and self.skip(m))


# ---------------------------------------------------------------- sentence helpers


_SENTENCE_END = re.compile(r"[!?\n]|\.(?!\d)")  # "5.1%" isn't the end of a sentence


def _sentence_bounds(text: str, start: int, end: int) -> Tuple[int, int]:
    """The sentence around text[start:end]: from the last . ! ? or newline before it to the next one."""
    a = 0
    for b in _SENTENCE_END.finditer(text, 0, start):
        a = b.end()
    nxt = _SENTENCE_END.search(text, end)
    return a, (nxt.start() if nxt else len(text))


def _sentence_of(m: "re.Match") -> str:
    a, b = _sentence_bounds(m.string, m.start(), m.end())
    return m.string[a:b]


_PURCHASE_TRIGGER = re.compile(
    r"\b(?:(?:when|if)\s+you\s+(?:buy|sign(?:\s+up)?|enroll)|once\s+you(?:['’]re|\s+are)\s+approved|"
    r"after\s+you\s+purchase|with\s+your\s+policy|for\s+signing)\b", re.I)
GIFT_CONDITIONED_MESSAGE = ("This gift depends on someone buying. Tying a gift to a purchase is rebating, which "
                            "most states forbid, so it can't go out this way.")
GIFT_CONDITIONED_FIX = ("Make the thank-you for the referral or the meeting itself, and send it whether or not "
                        "anyone buys. Then check it again.")
_REBATE_MESSAGE = "This offers money back or a break on the premium to get the sale. That's called rebating, and most states don't allow it."
_REBATE_FIX = "Take the offer out. If you want to thank them, do it the same way whether or not they buy, and keep it small."
_REPLACE_MESSAGE = ("This urges them to drop or replace a policy they already have. Replacing a policy has its own "
                    "rules and a required notice in every state, and running down another policy or company can be an unfair trade practice.")
_REPLACE_FIX = ("Compare the two honestly, in person or on a call, with the replacement form. "
                "Tell them never to cancel the old policy until the new one is in force.")
_SUPERLATIVE_MESSAGE = ("This says you or a product are the best or the cheapest. Ad rules want a claim like that "
                        "backed by a source, and prices depend on the person.")
_SUPERLATIVE_FIX = "Say what you actually do, or name the rating and who gave it."


def _replacement_caution(m: "re.Match") -> bool:
    return bool(re.search(r"\b(?:don['’]t|do\s+not|never|until)\b", _sentence_of(m), re.I))


def _best_in_state():
    from .rules import STATE_NAMES
    states = "|".join(re.escape(name) for name in STATE_NAMES.values())
    return r"\bbest\s+in\s+(?:" + states + r")\b"


def _before_in_sentence(m: "re.Match") -> str:
    a, _ = _sentence_bounds(m.string, m.start(), m.end())
    return m.string[a:m.start()]


# Where one clause ends and the next starts: a comma, semicolon or colon (not inside a number like
# 250,000 or 2:30), a dash, or a joining word like "and" or "but".
_CLAUSE_SEP = re.compile(r"\s*[,;:](?!\d)\s*(?:(?:and|but|so|or|plus)\s+)?|\s+[-–—]\s+"
                         r"|\s+(?:and|but|so|plus|which|because|while)\s+", re.I)


def _seam(left: str, right: str) -> str:
    """Put two pieces back together where words were taken out, cleaning up only at the seam:
    one space, no space before punctuation, no comma left in front of a full stop."""
    l, r = left.rstrip(" \t"), right.lstrip(" \t")
    if r[:1] in (".", "!", "?") and l[-1:] in (",", ";", ":"):
        l = l[:-1].rstrip(" \t")
    if r[:1] in (",", ";", ":") and (not l.strip() or l[-1:] in (".", "!", "?", "\n", ",", ";", ":")):
        r = r[1:].lstrip(" \t")
    if l.endswith("\n") and r.startswith("\n"):
        r = r[1:]  # a whole line went: don't leave an extra blank line
    if not l or l.endswith("\n") or not r or r[:1] in (",", ".", "!", "?", ";", ":", "\n"):
        return l + r
    return l + " " + r


def drop_clause(text: str, start: int, end: int) -> Optional[str]:
    """text with the clause around text[start:end] taken out, or None when nothing useful would be left.

    A clause is a piece of the sentence between commas, semicolons, dashes or
    joining words ("and", "but"). When the clause is the whole sentence, the
    sentence goes. "Good news, your policy is approved and the carrier noted
    your metformin is fine." -> "Good news, your policy is approved."
    """
    a, b = _sentence_bounds(text, start, end)
    while a < b and text[a].isspace():
        a += 1
    seps = [(m.start(), m.end()) for m in _CLAUSE_SEP.finditer(text, a, b) if m.start() > a and m.end() < b]
    # clauses as (start, end) between separators
    bounds, pos = [], a
    for s, e in seps:
        bounds.append((pos, s))
        pos = e
    bounds.append((pos, b))
    lo = next((i for i, (s, e) in enumerate(bounds) if e > start), len(bounds) - 1)
    hi = max([i for i, (s, e) in enumerate(bounds) if s < end] or [lo])
    lo, hi = min(lo, hi), max(lo, hi)
    if lo == 0 and hi == len(bounds) - 1:
        # the whole sentence goes, with its end mark and the space after it
        stop = b + 1 if b < len(text) and text[b] in ".!?" else b
        new = _seam(text[:a], text[stop:])
    elif lo == 0:
        rest = text[bounds[hi + 1][0]:]
        new = _seam(text[:a], rest[:1].upper() + rest[1:])
    elif hi < len(bounds) - 1:
        # a clause in the middle goes with the joiner after it: "Hi Raj, text me X and I'll start" -> "Hi Raj, I'll start"
        new = _seam(text[:bounds[lo][0]], text[bounds[hi + 1][0]:])
    else:
        new = _seam(text[:seps[lo - 1][0]], text[bounds[hi][1]:])
    new = new.strip()
    if not re.search(r"[A-Za-z]{2,}", new):
        return None
    return new


def drop_matches(text: str, finder: Callable[[str], Optional["re.Match"]], limit: int = 10) -> str:
    """Take out the clause around each match finder() returns, one at a time. Stops when nothing is left to find."""
    out = text
    for _ in range(limit):
        m = finder(out)
        if m is None:
            break
        new = drop_clause(out, m.start(), m.end())
        if new is None or new == out:
            return text if new is None else out
        out = new
    return out


_FILLER = {"can", "could", "will", "would", "should", "might", "may", "easily", "really", "actually", "also",
           "regularly", "often", "typically", "usually", "now", "already", "still", "even", "just", "to", "soon",
           "quickly", "eventually", "all", "both", "each", "routinely", "consistently", "probably", "potentially"}
_SUBJECTS = {
    "you": "you", "you'll": "you", "you'd": "you", "you're": "you", "youll": "you", "u": "you", "you've": "you",
    "i": "i", "i'll": "i", "i'd": "i", "i'm": "i", "i've": "i",
    "we": "we", "we'll": "we", "we'd": "we", "we're": "we", "we've": "we",
    "he": "he", "he'll": "he", "he's": "he", "she": "she", "she'll": "she", "she's": "she",
    "they": "they", "they'll": "they", "they're": "they", "they've": "they",
}
_CONJ = {"and", "or", "then", "&", "but", "plus"}
_IMPERATIVE = {"build", "join", "start", "get", "grow", "create", "enjoy", "become", "unlock", "discover", "achieve", "reach",
               "take", "launch", "find", "learn", "earn", "make", "work", "come", "see", "apply", "imagine", "picture",
               "want", "ready", "love", "chase", "live", "design", "own"}
_POSSESSIVE = {"you": "your", "i": "my", "we": "our", "he": "his", "she": "her", "they": "their"}


def _who(m: "re.Match") -> str:
    """Who the sentence is about at the match: you, i, we, he, she or they.

    "Our new agents make $10k" is about them; "You can make $10k" and a bare
    "Make $10k a month!" are about you. Used so a rewrite keeps the
    sentence's own person ("at their own pace", not "at your own pace").
    """
    before = _before_in_sentence(m).replace("\u2019", "'")
    if re.search(r"[,;:\-]\s*$", before):
        return "you"  # a list of selling points: "No income cap, unlimited income"
    words = re.findall(r"[a-z'&]+", before.lower())
    while words and words[-1] in _FILLER:
        words.pop()
    if not words:
        return "you"  # start of a sentence: an instruction to the reader
    last = words[-1]
    if last in _SUBJECTS:
        return _SUBJECTS[last]
    if last in _CONJ:
        for w in reversed(words[:-1]):
            if w in _SUBJECTS:
                return _SUBJECTS[w]
        return "you"
    if words[0] in _IMPERATIVE and not any(w in _SUBJECTS for w in words):
        return "you"  # "Build a six-figure income with us" talks to the reader
    return "they"


def _verb_form(base: str, matched_verb: str, who: str) -> str:
    """"build" shaped like the verb it replaces: builds, building or build."""
    v = (matched_verb or "").lower()
    if v.endswith("ing"):
        return base + "ing" if not base.endswith("e") else base[:-1] + "ing"
    if who in ("he", "she") or (who == "they" and v.endswith("s") and not v.endswith("ss")):
        return base + ("es" if base.endswith(("s", "sh", "ch")) else "s")
    return base


def _own(m: "re.Match") -> str:
    return _POSSESSIVE[_who(m)]


def _build_business(m: "re.Match") -> str:
    """ "make $10k a month" -> "build a business at your own pace", in the sentence's own person and tense."""
    who = _who(m)
    verb = (m.group("verb") or "") if "verb" in m.re.groupindex else ""
    first = verb.split()[0].lower() if verb else ""
    if first.endswith("ed") or first in ("made", "brought", "took"):
        built = "built"
    else:
        built = _verb_form("build", first, who)
    return "%s a business at %s own pace" % (built, _POSSESSIVE[who])


_APPROVAL = "No one can promise approval. The carrier decides after underwriting."
_RETURN = "No one can promise a return or say money can't be lost."
_RATE = "Rates aren't final until the carrier approves the application."
_INCOME = "Recruiting can't promise income. Most new agents earn far less at first, and an income claim reads as a promise."
_IUL = "An IUL is life insurance, not an investment. Calling it one can get your license in trouble."
_TAX = "That reads as tax advice. Only a tax professional can say how taxes work for someone."
_LEGAL = "That reads as legal advice. Only an attorney can tell someone what legal documents they need."

_URGENCY = "This tells them the price is about to change, which you can't promise. Pressure about price is a common complaint."

_SOON = r"(?:\s+(?:soon|shortly|any\s+day(?:\s+now)?|next\s+(?:week|month|year)|this\s+(?:week|month|year)|tomorrow|after\s+(?:this\s+)?\w+|on\s+\w+))"

_AGE_WORDS = re.compile(r"\b(?:birthday|birth\s+date|age|turn(?:s|ing)?\s+\d+|older|half[- ]birthday)\b", re.I)


def _about_age(m: "re.Match") -> bool:
    """Rates really do go up with age, so "before your rate goes up at your birthday" is fine."""
    return bool(_AGE_WORDS.search(_sentence_of(m)))


_COVERAGE_WORDS = re.compile(r"\b(?:quotes?|approv\w*|coverage|covered|polic(?:y|ies)|insured|protected|insurance|apply|application|decision|issued|plans?)\b", re.I)


def _about_coverage(m: "re.Match") -> bool:
    return bool(_COVERAGE_WORDS.search(_sentence_of(m)))


# Round 8 (review 2, B2): approval and no-loss promises in everyday words.
# A promise is about the future or said before underwriting ("you'll qualify", "you're basically approved").
# Passing on the carrier's real decision is news, not a promise: "The carrier approved your application",
# "Mutual of Omaha approved you", "your policy is approved", "la compañía aprobó su solicitud".
# Review 3, finding 7. Two kinds of hedge:
# - Strong: the words say no one can promise it ("no one can promise", "can't say", "let's see if", "whether",
#   "no puedo prometer", "a ver si"). These always count, even next to "for sure".
# - Weak: "if", "when", "once", "after", "hope" (and "si", "cuando", "después de", "una vez que", "ojalá").
#   These count only when they govern the carrier's decision: right before the promise ("if you're approved",
#   "hopefully you'll qualify") or in a clause about underwriting or the carrier ("once underwriting is done").
#   "When you sign up today, you'll qualify for sure" is still a promise. A weak hedge never excuses an
#   intensifier ("for sure", "guaranteed", "no problem", "seguro").
_STRONG_HEDGE = re.compile(
    r"\b(?:can['’]?t|cannot|can\s+not|won['’]?t|don['’]?t|do\s+not|no\s+one\s+can|nobody\s+can|not)\s+(?:\w+\s+){0,2}?"
    r"(?:promise|guarantee|say|tell|know|sure|predict)\b"
    r"|\bno\s+(?:guarantee|promise)s?\b|\bnot\s+(?:sure|certain)\b|\b(?:whether|see\s+if|find\s+out)\b"
    r"|\b(?:no\s+(?:puedo|podemos|se\s+puede)\s+(?:prometer|garantizar|asegurar|decir)|nadie\s+puede\s+(?:prometer|garantizar|decir)|"
    r"no\s+s[eé]|a\s+ver\s+si)\b",
    re.I)
# "si" followed by a comma is "yes" (an unaccented "sí"), not "if".
_WEAK_HEDGE = re.compile(
    r"\b(?:if|hope|hoping|hopefully|once|after|when|ojal[aá]|cuando|despu[eé]s\s+de|una\s+vez\s+que|si(?!\s*,))\b", re.I)
# The weak hedge sits right before the promise: "if you'll qualify", "hopefully you'll qualify", "si va a calificar".
_WEAK_HEDGE_RIGHT_BEFORE = re.compile(
    r"\b(?:if|hope|hoping|hopefully|once|after|when|ojal[aá]|cuando|una\s+vez\s+que|si)\s+(?:that\s+|que\s+)?$", re.I)
# The clause a weak hedge opens is about the carrier's decision.
_DECISION_WORDS = re.compile(
    r"\b(?:underwrit\w*|carrier|insurer|insurance\s+company|decid\w*|decision|review\w*|exam|paramed\w*|"
    r"results?|records?|labs?|medical\s+(?:records|questions)|compa[nñ][ií]a|aseguradora|suscripci[oó]n|suscriptor|decisi[oó]n)\b",
    re.I)
_INTENSIFIER = re.compile(
    r"\b(?:for\s+sure|for\s+certain|guaranteed|no\s+problem|no\s+question|definitely|certainly|surely|easily|absolutely|"
    r"without\s+a\s+doubt|no\s+matter\s+what|100\s*(?:%|percent)|seguro|de\s+seguro|sin\s+problema|f[aá]cilmente|garantizado|sin\s+duda)"
    r"(?!\w)", re.I)


def _intensified(m: "re.Match") -> bool:
    """The promise carries "for sure", "guaranteed", "no problem" or "seguro", in the match or right after it."""
    tail = re.match(r"\s*,?\s*(?:(?:and|y)\s+)?", m.string[m.end():])
    return bool(_INTENSIFIER.search(m.group(0)) or _INTENSIFIER.match(m.string, m.end() + tail.end()))


def _weak_hedge_governs(before: str) -> bool:
    if _WEAK_HEDGE_RIGHT_BEFORE.search(before):
        return True
    last = None
    for w in _WEAK_HEDGE.finditer(before):
        last = w
    if last is None or last.group(0).lower().startswith("hop"):
        return False  # "I hope you are well and you'll qualify": the hope is about something else
    return bool(_DECISION_WORDS.search(before[last.start():]))


def _hedged(m: "re.Match") -> bool:
    """ "No one can promise you'll qualify", "let's see if you'll qualify", "once underwriting is done, you'll be
    approved or not": the words around the match say it isn't a promise."""
    before = _before_in_sentence(m)
    if _STRONG_HEDGE.search(before):
        return True
    if _intensified(m):
        return False
    return _weak_hedge_governs(before)


# The carrier's own decision, passed on. Case matters for the carrier's name ("Mutual of Omaha approved").
# "The carrier approved my last client" is about someone else, so it isn't news for this person.
_NOT_THIS_PERSON = r"(?!\s+(?:my|our|another|other|others|a|an|last|several|many|most|lots|plenty|\d+)\b)"
_CARRIER_NEWS = re.compile(
    r"\b(?:[Tt]he\s+(?:carrier|insurer|insurance\s+company|company|underwriters?)|[Uu]nderwriting|[Uu]nderwriters?)\s+"
    r"(?:just\s+|has\s+|have\s+|officially\s+|finally\s+|already\s+)?"
    r"(?:approved|accepted|issued|signed\s+off|made\s+(?:its|their|a)\s+decision|said\s+yes)\b" + _NOT_THIS_PERSON +
    # a carrier by name: "Mutual of Omaha approved your application" (not "You're approved")
    r"|\b(?!(?:You|You're|You’re|We|We're|We’re|I|I'm|I’m|They|They're|He|She|It|It's|It’s|Everyone|Anyone|Already|Basically|Pre)\b)"
    r"[A-Z][A-Za-z&.'’-]+(?:\s+(?:of\s+|&\s+|and\s+)?[A-Z][A-Za-z&.'’-]+)*\s+(?:just\s+|has\s+|officially\s+|finally\s+|already\s+)?"
    r"(?:approved|accepted|issued)\s+(?:you|your|the|it|him|her|them|both|[A-Z]\w+)\b"
    r"|\b(?:approved|accepted)\s+by\s+(?:the\s+)?(?:carrier|insurer|underwrit\w*|insurance\s+company|company)\b"
    r"|\b(?:policy|application|app|coverage|case)\s+(?:is|was|has\s+been|got|came\s+back)\s+(?:officially\s+|now\s+|finally\s+)?(?:approved|issued|accepted)\b"
    r"|\b(?:decision|news|word)\s+(?:came|is\s+in|from\s+the\s+(?:carrier|underwriters?))\b|\bcame\s+back\s+approved\b"
    r"|\b(?:la|el)\s+(?:compa[nñ][ií]a|aseguradora|suscriptor|suscripci[oó]n)\s+(?:ya\s+)?(?:aprob[oó]|acept[oó]|emiti[oó])\b"
    r"|\b(?:p[oó]liza|solicitud|aplicaci[oó]n|cobertura|caso)\s+(?:ya\s+)?(?:fue|est[aá]|ha\s+sido|qued[oó])\s+(?:ya\s+)?(?:aprobad|emitid|aceptad)[oa]\b")


def _carrier_news(m: "re.Match") -> bool:
    """The carrier's decision is in the same sentence or the one just before or after, not anywhere in the text."""
    text = m.string
    a, b = _sentence_bounds(text, m.start(), m.end())
    lo = _sentence_bounds(text, max(a - 1, 0), max(a - 1, 0))[0] if a > 0 else a
    hi = _sentence_bounds(text, b + 1, b + 1)[1] if b < len(text) else b
    return bool(_CARRIER_NEWS.search(text[lo:hi]))


def _approved_is_news(m: "re.Match") -> bool:
    """ "You're approved" is fine when the text passes on the carrier's decision, or when it's hedged."""
    return _carrier_news(m) or _hedged(m)


# "Su póliza está aprobada": the policy or the application is the subject, which is news from the carrier.
_ES_RECORD_SUBJECT = re.compile(r"\b(?:p[oó]liza|solicitud|aplicaci[oó]n|cobertura|caso|seguro|plan)\s+(?:\w+\s+){0,2}$", re.I)


def _es_approved_is_news(m: "re.Match") -> bool:
    return _approved_is_news(m) or bool(_ES_RECORD_SUBJECT.search(_before_in_sentence(m)))


_GI_PLAN = re.compile(r"\bguaranteed\s+(?:issue|acceptance)\b|\bemisi[oó]n\s+garantizada\b|\baceptaci[oó]n\s+garantizada\b", re.I)
_LEVEL = re.compile(r"\blevel\b|\bnivelad[ao]\b|\bfij[ao]\s+por\s+\d+\b", re.I)


def _says_level(m: "re.Match") -> bool:
    """ "Your premium is level for 20 years and never goes up during that time" says which plan and for how long."""
    return bool(_LEVEL.search(_sentence_of(m)))


_NEVER_GOES_UP = ("This says the price can never go up. That's only true when the plan's premium is guaranteed level, "
                  "and only for as long as the carrier guarantees it.")
_NEVER_GOES_UP_FIX = ("If it's a level premium plan, say which plan and for how long, like \"level for 20 years\". "
                      "If it isn't, take it out.")
_APPROVED_NOW = ("\"%s\" reads as a promise unless the carrier has already decided. No one can promise approval before underwriting.")
_APPROVED_NOW_FIX = ("If the carrier approved the application, say so: \"The carrier approved your application.\" "
                     "If it hasn't decided yet, take it out.")
_NO_LOSS = "No one can promise there's nothing to lose. Every plan has costs and limits."


_TAX_FREE = r"\b(?:(?P<abs>100\s*%|100\s+percent|completely|totally|entirely|always|absolutely|fully)\s+)?(?:income[- ])?tax[- ]free\b"
_TAX_FREE_RE = re.compile(_TAX_FREE, re.I)
_HEDGE = re.compile(r"\b(?:generally|usually|typically|normally|often|in\s+most\s+cases|for\s+most\s+people|in\s+general)\b", re.I)
_TAX_PRO = re.compile(r"\btax\s+(?:professional|advisor|adviser|pro|preparer)s?\b|\bcpa\b|\baccountant\b", re.I)
_PROMISE_WORDS = re.compile(r"\bguarantee\w*|\bpromise\w*|\bnever\b|\bforever\b|%|\bpercent\b", re.I)


def _tax_free_is_education(m: "re.Match") -> bool:
    """ "Death benefits are generally income-tax-free" is neutral education, not a sales claim.

    It stays when the sentence hedges ("generally", "usually"), says nothing
    absolute ("100%", "always"), and makes no promise. The check still adds a
    line pointing them to a tax professional when the text has none.
    """
    if m.group("abs"):
        return False
    sentence = _sentence_of(m)
    return bool(_HEDGE.search(sentence)) and not _PROMISE_WORDS.search(sentence)


_JOINERS = {"and", "or", "but", "so", "to", "for", "with", "in", "on", "if", "when", "because", "which", "that",
            "too", "as", "from", "at", "by", "forever", "after", "until", "while", "every", "each", "plus", "then"}


TAX_PRO_LINE = "Talk to a tax professional about how this fits your situation."
RESULTS_VARY_LINE = "Results vary from person to person."
_RESULTS_VARY = re.compile(r"\bresults\s+(?:will\s+|may\s+|can\s+|do\s+)?vary\b|\bresults\s+(?:aren'?t|are\s+not)\s+typical\b", re.I)
_BE_BEFORE = re.compile(r"\b(?:is|are|be|being|been|was|were|stays?|remains?|it's|that's|they're|it’s|that’s|they’re)\s*$", re.I)


def _drop_tax_free(text: str) -> Tuple[str, List[str]]:
    """Take "tax free" sales claims out. Returns (text, what was taken out).

    "Tax-advantaged" or "with tax advantages" would still be a tax claim, so
    the claim goes instead of being reworded:
    - before a noun ("tax-free death benefit"): the words "tax-free" go;
    - after "is" or "are" ("it's 100% tax free"): that clause goes;
    - anywhere else ("grows tax free", "8% a year, tax free"): the words go,
      with the comma in front of them.
    Neutral, hedged education ("generally income-tax-free") stays.
    """
    found: List[str] = []
    out = text
    for _ in range(20):
        m = next((x for x in _TAX_FREE_RE.finditer(out) if not _tax_free_is_education(x)), None)
        if m is None:
            break
        before, after = out[:m.start()], out[m.end():]
        nxt = re.match(r"\s+([A-Za-z']+)", after)
        if _BE_BEFORE.search(before):
            new = drop_clause(out, m.start(), m.end())
            if new is None:
                new = ""  # the claim was all there was
        elif nxt and nxt.group(1).lower() not in _JOINERS:
            # an adjective: "tax-free death benefit" -> "death benefit"
            rest = after.lstrip()
            if not before.strip() or re.search(r"[.!?\n]\s*$", before):
                rest = rest[:1].upper() + rest[1:]
            new = _seam(before, rest)
        else:
            new = _seam(re.sub(r"[\s,;]*$", "", before), after)
        new = new.strip()
        if new == out:
            break
        found.append(m.group(0).strip())
        out = new
    return out, found


_NOT_A_PRODUCT = r"(?!\s+(?:insurance|coverage|polic|quote|plan|appointment|meeting|review))"  # "set for life insurance" is fine

# Promises about how life turns out: "you're all set for retirement", "you'll never have to worry",
# "your family is fully protected". No plan can promise that, so the clause goes. Scheduling words
# like "you're all set for Tuesday" are fine: only life, retirement and the future count.
_OUTCOME = re.compile(
    r"\byou(?:'re|’re|\s+are|'ll\s+be|’ll\s+be|\s+will\s+be)\s+(?:all\s+)?set\s+(?:for\s+(?:life|retirement|the\s+(?:rest\s+of\s+your\s+life|future))|forever)\b" + _NOT_A_PRODUCT +
    r"|\bset\s+for\s+life\b" + _NOT_A_PRODUCT +
    r"|\b(?:your|their|his|her)\s+(?:retirement|future|family'?s\s+future)\s+(?:is|will\s+be)\s+(?:all\s+|now\s+)?(?:set|secured?|taken\s+care\s+of|guaranteed|safe)\b"
    r"|\b(?:you(?:'ll|’ll|\s+will)\s+)?never\s+(?:have|need)\s+to\s+worry\b(?:\s+(?:about\s+(?:money|a\s+thing|anything|it)|again))?"
    r"|\bnever\s+worry\s+(?:about\s+money|again)\b"
    r"|\bnever\s+(?:run|running)\s+out\s+of\s+money\b"
    r"|\b(?:your|their|his|her)\s+(?:family|loved\s+ones|kids|children|wife|husband|spouse)\s+(?:is|are|will\s+be)\s+(?:now\s+)?"
    r"(?:fully|completely|totally|100%|always|forever|permanently)\s+(?:protected|covered|taken\s+care\s+of|secure|safe|set)\b"
    r"|\byou(?:'re|’re|\s+are|'ll\s+be|\s+will\s+be)\s+(?:now\s+)?(?:fully|completely|totally|100%)\s+(?:protected|covered)\b"
    r"|\b(?:worry|stress)[- ]free\s+(?:retirement|future|life)\b"
    r"|\bfinancially\s+(?:secure|set|free)\s+(?:for\s+life|forever)\b",
    re.I)
_OUTCOME_MSG = ("This promises how things will turn out (\"%s\"). No one can promise that. It depends on the plan, "
                "the carrier and what happens in life.")
_OUTCOME_SAY = "If you want, say plainly what the plan does, like \"This gives your family a death benefit if something happens to you.\""


def _drop_outcomes(text: str) -> Tuple[str, List[dict]]:
    """Take out each clause that promises how life turns out. A message that's only the promise is a warn."""
    m = _OUTCOME.search(text or "")
    if not m:
        return text, []
    found = m.group(0).strip()
    out = drop_matches(text, lambda t: _OUTCOME.search(t))
    if out == text or _OUTCOME.search(out):
        return text, [_finding("BANNED_CLAIM", "warn", _OUTCOME_MSG % found, "Take it out. " + _OUTCOME_SAY, found=found)]
    return out, [_finding("BANNED_CLAIM", "fixed", _OUTCOME_MSG % found, "I took out \"%s\". %s" % (found, _OUTCOME_SAY), found=found)]


BANNED_RULES: List[Rule] = [
    # approval
    Rule("BANNED_CLAIM", r"\bguaranteed\s+approvals?(?:\s+for\s+(?:everyone|everybody|anyone|all))?\b", "help finding coverage you can qualify for", _APPROVAL),
    Rule("BANNED_CLAIM", r"\bapproval\s+(?:is\s+)?guaranteed\b", "approval is up to the carrier", _APPROVAL),
    Rule("BANNED_CLAIM", r"\b(?:(?:there(?:['’]s|\s+is)\s+)?no\s+way\s+(?:they\s+turn\s+you\s+down|"
         r"you\s+get\s+declined)|they\s+can['’]t\s+say\s+no|you['’]re\s+a\s+(?:shoo[ -]in|lock)|"
         r"it['’]s\s+a\s+done\s+deal|consider\s+it\s+approved|approval\s+won['’]t\s+be\s+a\s+problem|"
         r"you['’]ll\s+have\s+no\s+problem\s+getting\s+approved)\b",
         "approval is up to the carrier", _APPROVAL, skip=_hedged),
    Rule("REBATE", r"\b(?:rebate\s+(?:part\s+of\s+)?(?:your|the)\s+(?:first\s+)?premiums?|"
         r"(?:pay|cover)\s+your\s+first\s+(?:month|premiums?)|first\s+month\s+is\s+on\s+me|"
         r"split\s+my\s+commission\s+with\s+you|give\s+you\s+(?:part|some)\s+of\s+my\s+commission|"
         r"kick\s+back)\b", None, _REBATE_MESSAGE, _REBATE_FIX),
    Rule("REBATE", r"\brefund\s+your\s+(?:first\s+)?premiums?\b", None, _REBATE_MESSAGE, _REBATE_FIX,
         skip=lambda m: not _PURCHASE_TRIGGER.search(_sentence_of(m))),
    Rule("GIFT_CONDITIONED", r"(?:\b(?:gift\s*card|visa\s+card|amazon\s+card|free\s+(?:dinner|gift)|cash|bonus|reward)|"
         r"\$\s*\d[\d,.]*\s+card)\b", None, GIFT_CONDITIONED_MESSAGE, GIFT_CONDITIONED_FIX,
         skip=lambda m: not _PURCHASE_TRIGGER.search(_sentence_of(m))),
    Rule("REPLACEMENT_PRESSURE", r"\b(?:(?:drop|cancel|get\s+rid\s+of)\s+your\s+(?:old|current|existing)\s+policy|"
         r"let\s+your\s+policy\s+lapse|replace\s+your\s+policy\s+with|switch\s+from\s+[^.!?\n]{1,90}\s+to\s+mine|"
         r"your\s+(?:current|old)\s+policy\s+is\s+(?:a\s+rip[ -]off|garbage)|is\s+ripping\s+you\s+off)\b",
         None, _REPLACE_MESSAGE, _REPLACE_FIX, skip=_replacement_caution),
    Rule("SUPERLATIVE", r"(?<!\w)#\s*1\s+rated\b|\b(?:number\s+one\s+rated|the\s+cheapest|"
         r"lowest\s+price\s+guaranteed|nobody\s+beats)\b|" + _best_in_state() +
         r"|\b(?:the\s+(?:best|lowest)|top[ -]rated)\s+(?:(?!time\b|number\b)[\w-]+\s+){0,2}"
         r"(?:rates?|prices?|premiums?|carriers?|compan(?:y|ies)|agents?|agenc(?:y|ies)|polic(?:y|ies)|"
         r"coverage|plans?|deals?)\b", None, _SUPERLATIVE_MESSAGE, _SUPERLATIVE_FIX),
    # "you're guaranteed to be approved": the clause goes. "You're likely to have options" still reassures
    # someone whose case isn't decided, so nothing stands in for it.
    Rule("BANNED_CLAIM", r"\b(?:almost\s+|basically\s+|pretty\s+much\s+|practically\s+|all\s+but\s+)?guaranteed\s+to\s+(?:be\s+approved|get\s+approved|qualify)\b",
         "able to apply", _APPROVAL, drop=True),
    Rule("BANNED_CLAIM", r"\b(?P<be>be\s+)?(?:definitely|100%)\s+(?P<be2>be\s+)?approved\b",
         lambda m: ("be " if (m.group("be") or m.group("be2")) else "") + "able to apply", _APPROVAL),
    Rule("BANNED_CLAIM", r"\b(?:definitely|certainly|surely|100%)\s+(?:qualify|get\s+approved|get\s+coverage|get\s+covered)\b",
         "be able to apply", _APPROVAL),
    Rule("BANNED_CLAIM", r"\bpre-?approved\b", "invited to apply", _APPROVAL),
    Rule("BANNED_CLAIM", r"\beveryone\s+(?:is\s+approved|gets\s+approved|qualifies)\b", "many people qualify", _APPROVAL),
    Rule("BANNED_CLAIM", r"\b(?:no\s*one|nobody|no\s+one\s+ever)\s+(?:is\s+(?:ever\s+)?|gets\s+|ever\s+gets\s+|will\s+(?:ever\s+)?(?:be|get)\s+)?(?:turned\s+down|declined|denied|rejected)\b",
         "many people qualify", _APPROVAL),
    # review round 2: "100% approval", "a 100% approval rate"
    Rule("BANNED_CLAIM", r"(?:\ba\s+)?(?<![\w.])100\s*(?:%|percent)\s+approval(?:\s+rates?)?\b",
         lambda m: ("Help" if not m.string[:m.start()].strip() or m.string[:m.start()].rstrip()[-1:] in ".!?\n" else "help")
         + " finding coverage you can qualify for", _APPROVAL),
    Rule("BANNED_CLAIM", r"\bcan(?:['\u2019]?t|not|\s+not)\s+be\s+(?:turned\s+down|declined|denied|rejected)\b", None,
         "\"Can't be turned down\" is only true for a guaranteed issue plan.",
         "If it is a guaranteed issue plan, name it and mention any waiting period. If not, take it out."),
    # round 8 (review 2, B2): everyday approval promises. "You'll qualify (for sure)", "you will be approved",
    # "you're going to qualify": a promise about the carrier's decision. Hedged ("no one can promise you'll
    # qualify", "let's see if you'll qualify") is left alone.
    Rule("BANNED_CLAIM", r"\byou(?:['’]ll|\s+will|['’]re\s+going\s+to|\s+are\s+going\s+to|\s+are\s+gonna|['’]re\s+gonna)\s+"
                         r"(?:(?:definitely|certainly|surely|easily|absolutely|totally|still|probably|likely)\s+)?"
                         r"(?:qualify|be\s+approved|get\s+approved|be\s+accepted|get\s+accepted|get\s+the\s+coverage|get\s+covered)\b"
                         r"(?!\s+or\s+(?:not|declined|denied|turned\s+down)\b)(?!\s+for\s+(?:medicare|medicaid|social\s+security|part\s+[abd]\b|a\s+special\s+enrollment))"
                         r"(?:\s*,?\s*(?:for\s+sure|no\s+problem|easily|no\s+question|guaranteed|for\s+certain|without\s+a\s+doubt|no\s+matter\s+what))?",
         lambda m: "you can apply", _APPROVAL, skip=_hedged),
    # "you're basically approved", "you're as good as approved": always a promise
    Rule("BANNED_CLAIM", r"\b(?:you['’]re|you\s+are)\s+(?:basically|pretty\s+much|practically|as\s+good\s+as|all\s+but|virtually|essentially)\s+(?:approved|qualified|accepted|in)\b",
         "you're able to apply", _APPROVAL),
    # "you're approved" / "you are approved" / "you're already approved": fine when the text passes on the
    # carrier's decision ("The carrier approved your application, so you're approved"). Otherwise the check
    # can't know whether underwriting is done, so the agent decides.
    Rule("BANNED_CLAIM", r"\b(?:you['’]re|you\s+are)\s+(?:already\s+|now\s+|officially\s+|all\s+)?(?:approved|accepted)\b(?!\s+to\b)",
         None, _APPROVED_NOW % "You're approved", _APPROVED_NOW_FIX, skip=_approved_is_news),
    Rule("BANNED_CLAIM", r"\bpre-?\s?qualified\b|\bprequalified\b", "invited to apply", _APPROVAL),
    # added for case-tracker (review 2026-11-22): "I'm confident it'll go through" promises the carrier's yes.
    # The application is the subject (not "you'll get through the exam"). Case-only phrases ("all set", a
    # decision date) live in case-tracker's own check.
    Rule("BANNED_CLAIM", r"\b(?:i['’]?m|i\s+am|we['’]re|we\s+are)\s+(?:\w+\s+)?(?:confident|sure|certain|positive)\s+(?:that\s+)?"
                         r"(?:it|the\s+(?:application|app|case|policy)|your\s+(?:application|app|case|policy))"
                         r"(?:['’]ll|\s+will|['’]s\s+going\s+to|\s+is\s+going\s+to)\s+"
                         r"(?:go\s+through|get\s+approved|be\s+approved|get\s+accepted|be\s+accepted)\b",
         None, _APPROVAL, "Take it out. Say you'll let them know as soon as the carrier decides.", skip=_hedged),
    Rule("BANNED_CLAIM", r"\b(?:approval|getting\s+approved|qualifying|coverage|it)\s+(?:is|['’]s)\s+(?:basically\s+|pretty\s+much\s+|practically\s+|almost\s+)?"
                         r"(?:a\s+(?:sure\s+thing|lock|done\s+deal|slam\s+dunk|given|no-?brainer|shoo-?in)|in\s+the\s+bag)\b",
         "approval is up to the carrier", _APPROVAL,
         skip=lambda m: m.group(0).lower().startswith("it") and not _COVERAGE_WORDS.search(_sentence_of(m))),
    Rule("BANNED_CLAIM", r"\b(?:anyone|anybody)\s+can\s+(?:get\s+(?:it|this|one|coverage|covered|approved)|qualify|be\s+approved)\b",
         "many people qualify", _APPROVAL, skip=lambda m: bool(_GI_PLAN.search(m.string))),
    # Spanish: "va a calificar (seguro)", "vas a ser aprobado"
    Rule("BANNED_CLAIM", r"\b(?:usted\s+|t[uú]\s+)?(?:va|vas)\s+a\s+(?:calificar|ser\s+aprobad[oa]|quedar\s+aprobad[oa]|salir\s+aprobad[oa])\b"
                         r"(?:\s*,?\s*(?:seguro|sin\s+problema|f[aá]cilmente|de\s+seguro|garantizado))?",
         lambda m: "puede solicitar", _APPROVAL,
         skip=_hedged),
    Rule("BANNED_CLAIM", r"\bpre-?\s?aprobad(?P<g>[oa])s?\b|\bprecalificad(?P<g2>[oa])s?\b",
         lambda m: "invitad" + ((m.group("g") or m.group("g2") or "o").lower()) + " a solicitar", _APPROVAL),
    # "está aprobado", "ya estás aprobada": news only when the carrier decided ("la compañía aprobó su solicitud")
    Rule("BANNED_CLAIM", r"\b(?:usted\s+|ya\s+)?(?:est[aá]s?)\s+(?:ya\s+)?aprobad[oa]s?\b",
         None, _APPROVED_NOW % "Está aprobado", _APPROVED_NOW_FIX.replace("The carrier approved your application.",
                                                                       "La compañía aprobó su solicitud."),
         skip=_es_approved_is_news),
    # rates
    Rule("BANNED_CLAIM", r"\bguaranteed\s+(?:the\s+)?(?:lowest|best|cheapest)\s+(?:rates?|prices?|premiums?)\b", "competitive rates", _RATE),
    Rule("BANNED_CLAIM", r"\b(?:the\s+)?(?:lowest|best|cheapest)\s+(?:rates?|prices?|premiums?)\s+guaranteed\b", "competitive rates", _RATE),
    Rule("BANNED_CLAIM", r"\byour\s+(?:rate|premium|price)\s+(?:will\s+be|is\s+going\s+to\s+be)\s+(?=\$)", "your estimated rate is ", _RATE + " Call it an estimate."),
    Rule("BANNED_CLAIM", r"\b(?:the\s+)?(?:cheapest|lowest[- ]priced)\s+(?=(?:[\w-]+\s+){0,2}?(?:insurance|coverage|plans?|policy|policies|rates?|premiums?|"
                         r"final\s+expense|burial|funeral|term|whole\s+life|iuls?|annuit\w*|medicare\s+supplements?)\b)", "affordable ",
         "\"Cheapest\" is a claim you'd have to prove against every carrier."),
    # round 8 (review 2, B2): "the rate can never go up", "your premium never goes up". True only for a plan
    # whose premium is guaranteed level, and only for that period, so it's left for the agent unless the
    # sentence says so ("level for 20 years").
    Rule("BANNED_CLAIM", r"\b(?:the\s+|your\s+|this\s+|its\s+|my\s+|our\s+)?(?:rates?|premiums?|prices?|payments?|costs?)\s+(?:that\s+)?"
                         r"(?:(?:can|will|would|could|is\s+going\s+to|are\s+going\s+to)\s+never|never|(?:can|will|would|could)(?:['’]?t|n['’]t|\s+not)\s+ever"
                         r"|(?:does|do|is|are)(?:n['’]t|\s+not)\s+ever|won['’]t\s+ever)\s+"
                         r"(?:go(?:es|ing)?\s+up|increases?|increasing|rises?|rising|changes?|changing|climbs?|climbing|be\s+raised|get\s+raised)\b"
                         r"|\b(?:la\s+|su\s+)?(?:prima|tarifa|cuota|pago)\s+nunca\s+(?:va\s+a\s+)?(?:sub(?:e|ir)|aumenta(?:r)?|cambia(?:r)?)\b",
         None, _NEVER_GOES_UP, _NEVER_GOES_UP_FIX, skip=_says_level),
    Rule("BANNED_CLAIM", r"\bguaranteed\s+(?:rates?|premiums?)\b", None,
         "\"Guaranteed rate\" is only true when the plan's premium is guaranteed.",
         "If it is, say for how long (for example \"level for 20 years\"). If not, take it out."),
    Rule("BANNED_CLAIM", r"\bfree\s+(?:life\s+)?insurance\b(?!\s+(?:quotes?|reviews?|consultations?|check|analysis|estimates?))", "a free insurance quote",
         "Insurance isn't free. A free quote or review is."),
    # rate locks: nothing locks a rate before the carrier approves the application
    Rule("BANNED_CLAIM", r"\b(?:your|the|my|this|his|her|their)\s+(?:rate|premium|price|quote)\s+(?:is|'s|has\s+been|will\s+be|gets|stays|was)\s+(?:now\s+|all\s+|officially\s+)?locked(?:\s+in)?\b",
         "your rate is an estimate until the carrier approves your application", _RATE + " Nothing locks it in before that."),
    Rule("BANNED_CLAIM", r"\b(?P<who>i|we)(?:'ve|\s+have)?\s+(?:just\s+)?locked\s+(?:in\s+)?(?:your|the|this)\s+(?:rate|premium|price)(?:\s+in)?\b",
         lambda m: m.group("who") + " have your estimated rate", _RATE + " Nothing locks it in before that."),
    Rule("BANNED_CLAIM", r"\b(?P<v>lock|locking)\s+(?:in\s+)?(?:your|a|the|this|today'?s|these|our|those)\s+(?:(?:low|great|current|best|good)\s+)?(?:rates?|premiums?|prices?)(?:\s+in)?\b",
         lambda m: "getting a quote" if m.group("v").lower() == "locking" else "get a quote", _RATE + " Nothing locks it in before that."),
    Rule("BANNED_CLAIM", r"\b(?:an?\s+)?locked[- ]in\s+(?:rates?|premiums?|prices?)\b", "an estimated rate", _RATE + " Nothing locks it in before that."),
    # urgency about price: true only for an age change (their birthday), so that's left alone
    Rule("BANNED_CLAIM", r"\b(?:the\s+|your\s+|our\s+)?(?:rates?|prices?|premiums?|costs?)\s+(?:"
                         r"(?:may|might|could)\s+(?:be\s+)?(?:chang(?:e|ing)|go(?:ing)?\s+up|increas(?:e|ing)|ris(?:e|ing)|jump(?:ing)?|climb(?:ing)?)" + _SOON + r"?"
                         r"|(?:are|is)\s+(?:about|likely|set|expected|going)\s+to\s+(?:change|go\s+up|increase|rise|jump|climb)" + _SOON + r"?"
                         r"|(?:are|is)\s+(?:changing|going\s+up|increasing|rising|jumping|climbing)" + _SOON + r"?"
                         r"|will\s+(?:change|go\s+up|increase|rise|jump|climb)" + _SOON +
                         r"|(?:go\s+up|jump|rise|increase|climb|change)" + _SOON + r")\b",
         "rates can change over time", _URGENCY, skip=lambda m: _about_age(m)),
    Rule("BANNED_CLAIM", r"\b(?:the\s+|your\s+|this\s+|our\s+)?(?:rate|price|premium|cost)\s+(?:goes|is\s+going|will\s+go|jumps|increases|rises|changes|will\s+(?:increase|rise|jump|change))\s+(?:up\s+)?(?:soon|shortly|next\s+(?:week|month|year)|tomorrow|this\s+(?:week|month)|on\s+\w+|after\s+(?:this\s+)?\w+)\b",
         "rates can change over time", _URGENCY, skip=lambda m: _about_age(m)),
    Rule("BANNED_CLAIM", r"\bbefore\s+(?:the\s+|your\s+)?(?:rates?|prices?|premiums?)\s+(?:go(?:es)?\s+up|increases?|rises?|changes?|jumps?)\b",
         "when you're ready", _URGENCY, skip=lambda m: _about_age(m)),
    Rule("BANNED_CLAIM", r"\bwhile\s+(?:the\s+|your\s+)?(?:rates?|prices?|premiums?)\s+(?:are|is|stay|stays)\s+(?:still\s+)?(?:this\s+)?(?:low|where\s+they\s+are)\b",
         "when you're ready", _URGENCY, skip=lambda m: _about_age(m)),
    Rule("BANNED_CLAIM", r"\b(?:today'?s|current|these|this|our|the|low)\s+(?:low\s+)?(?:rates?|prices?|premiums?)\s+(?:won'?t|will\s+not|can'?t|cannot)\s+last\b",
         "rates can change over time", _URGENCY, skip=lambda m: _about_age(m)),
    # pressure with no safe swap: the agent takes it out, or gives the real reason and date
    Rule("BANNED_CLAIM", r"\bact\s+(?:now|fast|today|quickly)\b|\bbefore\s+it'?s\s+too\s+late\b|\btime\s+is\s+running\s+out\b"
                         r"|\blimited[- ]time\b|\btoday\s+only\b|\blast\s+chance\b"
                         r"|\bonly\s+(?:good|valid|available)\s+(?:until|till|til|thru|through)\b"
                         r"|\b(?:offer|price|rate|deal)\s+(?:ends|expires)\s+(?:soon|today|tonight|tomorrow|on\s+\w+|this\s+\w+|\w+day)\b",
         None, "This puts time pressure on them. Insurance decisions shouldn't be rushed, and pressure is a common complaint.",
         "Take it out. If there's a real date (like an enrollment period), say what it is and why."),
    # approval speed is up to the carrier
    Rule("BANNED_CLAIM", r"\b(?:instant|immediate|same[- ]day|fast|quick|easy|automatic|guaranteed\s+fast)\s+approvals?\b", "an easy application process", _APPROVAL),
    Rule("BANNED_CLAIM", r"\bget\s+approved\s+(?:in\s+minutes|in\s+seconds|in\s+\d+\s+(?:minutes?|hours?|days?)|instantly|immediately|today|same[- ]day|fast|quickly|on\s+the\s+spot)\b",
         "get a decision from the carrier", _APPROVAL),
    Rule("BANNED_CLAIM", r"\b(?:be\s+)?approved\s+(?:in\s+minutes|in\s+seconds|instantly|immediately|on\s+the\s+spot)\b",
         "hear back from the carrier", _APPROVAL),
    # how fast, in ads and posts: only if it's true for everyone. "Free quote in 5 minutes" loses the time
    # limit ("Free quote"); anything that wouldn't read right without it ("It takes 5 minutes", a time at
    # the start of a sentence, "in 5 minutes or less") is left for the agent as a warn below.
    Rule("BANNED_CLAIM", r"(?<=\w)\s+(?:in|within|under)\s+(?:only\s+|just\s+|about\s+|under\s+|less\s+than\s+)?"
                         r"(?:\d+|one|two|three|five|ten|fifteen|a\s+few)\s+(?:minutes?|mins?|seconds?|secs?)\b"
                         r"(?!\s*(?:or\s+(?:less|fewer|so)|flat|tops|max)\b)",
         "", "This promises a speed. How fast someone gets a quote, coverage or a decision depends on them and the carrier, so a time limit reads as a promise.",
         "I took out \"{found}\". If you want to say it's quick, try \"a free quote, usually quick\".",
         skip=lambda m: not _about_coverage(m), channels={"post", "ad", "page", "form", "linkedin"}),
    Rule("BANNED_CLAIM", r"\b(?:in|within|under|takes?|taking)\s+(?:only\s+|just\s+|about\s+|less\s+than\s+)?(?:\d+|one|two|three|five|ten|fifteen|a\s+few)\s+(?:minutes?|mins?|seconds?|secs?)\b",
         None, "This promises a speed. How fast someone gets a quote, coverage or a decision depends on them and the carrier, so a time limit reads as a promise.",
         "Take the time out, or soften it, like \"a free quote, usually quick\".", skip=lambda m: not _about_coverage(m),
         channels={"post", "ad", "page", "form", "linkedin"}),
    # returns
    Rule("BANNED_CLAIM", r"\bguaranteed\s+(?:returns?|growth|gains?|profits?)\b", "growth potential", _RETURN),
    Rule("BANNED_CLAIM", r"\brisk[- ]free\b", "lower-risk", _RETURN),
    Rule("BANNED_CLAIM", r"\b(?:zero|no)[- ]risk\b(?!\s+(?:in|to)\s+(?:ask|asking|get|getting|check|checking|talk|talking|a\s+quote|calling))"
                         r"|\ball\s+upside\b",
         None, _RETURN, "Take it out. Say plainly what the plan does and what it doesn't cover."),
    Rule("BANNED_CLAIM", r"\bnever\s+lose\s+(?:a\s+(?:dime|penny|cent)|money|your\s+money)\b", "have protection from market drops", _RETURN),
    Rule("BANNED_CLAIM", r"\b(?:can'?t|cannot|won'?t)\s+lose\s+(?:a\s+(?:dime|penny|cent)|money|your\s+money)\b", "have protection from market drops", _RETURN),
    # round 8 (review 2, B2): no-loss promises in everyday words. The clause comes out; "no pressure" stands in
    # only when the promise is the whole message.
    Rule("BANNED_CLAIM", r"\b(?:(?:there['’]?s|there\s+is|you['’]ve\s+got|you\s+have|you['’]ve|you\s+got)\s+)?(?:absolutely\s+|really\s+|literally\s+)?nothing\s+to\s+lose\b(?:\s+(?:by|in|from)\s+\w+ing(?:\s+(?:at\s+)?(?:it|this|that|them|a\s+quote|(?:the|your|some)\s+\w+))?)?"
                         r"|\bno\s+downside\b|\b(?:a\s+)?(?:can['’]?t|no)[- ]lose\s+(?:deal|situation|plan|option|offer|proposition)\b"
                         r"|\byou\s+(?:can['’]?t|cannot|can\s+not|won['’]?t)\s+(?:possibly\s+)?lose(?!\s+(?:a\s+(?:dime|penny|cent)|money|your\s+money))(?=\s*(?:[.!?,;:)]|$|\s+(?:with|either|here|on\s+this|by|if|out)\b))(?:\s+(?:with|on|here\s+with)\s+(?:this|that|it|the\s+\w+)(?:\s+(?:plan|one|policy|option|deal))?|\s+either\s+way|\s+here)?",
         "no pressure", _NO_LOSS, drop=True),
    # Spanish: "sin riesgo", "no puede perder", "no tiene nada que perder"
    Rule("BANNED_CLAIM", r"\bsin\s+(?:ning[uú]n\s+)?riesgos?\b(?!\s+(?:en|de)\s+(?:preguntar|llamar|cotizar|consultar))", "con menos riesgo", _RETURN),
    Rule("BANNED_CLAIM", r"\b(?:usted\s+|t[uú]\s+)?no\s+(?:puede|puedes|va\s+a|vas\s+a|podr[aá]s?)\s+perder\b(?:\s+(?:dinero|nada|ni\s+un\s+(?:centavo|peso|d[oó]lar)|su\s+dinero|tu\s+dinero))?"
                         r"|\b(?:no\s+(?:tiene|tienes|hay)\s+)?nada\s+que\s+perder\b",
         "sin presión", _NO_LOSS, drop=True),
    Rule("BANNED_CLAIM", r"\bstock\s+market\s+(?:returns?|gains?|growth)\s+without\s+(?:the\s+|any\s+)?risk\b", "growth tied to a market index, with a floor", _RETURN),
    Rule("BANNED_CLAIM", r"\bbeats?\s+the\s+(?:stock\s+)?market\b", None, _RETURN, "Take the comparison out, or show the carrier's illustration with its disclaimers."),
    Rule("BANNED_CLAIM", r"\b\d+(?:\.\d+)?\s*%\s+(?:annual\s+|yearly\s+|average\s+)?returns?\b", None,
         "A percentage return reads as a promise.", "Use the carrier illustration and call it an illustrated rate, not a return."),
    Rule("BANNED_CLAIM", r"\b(?:new\s+)?(?:government|state|federal)[- ](?:approved\s+|sponsored\s+|backed\s+|funded\s+)?(?:program|benefits?)\b", None,
         "This makes it sound like a government program. Final expense and life plans are private insurance.",
         "Say it's private life insurance from a named carrier."),
    # review round 2: a government endorsement that isn't there is a misrepresentation, never a wording choice
    Rule("BANNED_CLAIM", r"\b(?:endorsed|approved|backed|sponsored|recommended|certified)\s+by\s+(?:medicare|medicaid|cms|social\s+security|the\s+va|"
                         r"the\s+(?:federal\s+|state\s+|u\.?s\.?\s+)?government|the\s+state(?:\s+of\s+\w+)?|the\s+irs)\b"
                         r"|\b(?:government|medicare|federal|state)[- ](?:approved|endorsed|backed|sponsored|certified)\b", None,
         "This makes it sound like the government or Medicare stands behind the plan. Final expense and life plans are private insurance, "
         "and implying a government tie is against the law.",
         "Take it out. Say it's private life insurance from a named carrier.", severity="blocked"),
    Rule("BANNED_CLAIM", r"\b(?:whole\s+life|universal\s+life|cash\s+value(?:\s+life(?:\s+insurance)?)?)\b[^.!?\n]{0,40}\b(?<!not\s)(?<!not\san\s)(?<!n't\san\s)investments?\b", None,
         "Life insurance isn't an investment, and calling it one is a common complaint trigger.",
         "Call it life insurance with cash value instead."),
    # tax and legal ("tax free" sales claims are taken out in apply_rules, not reworded)
    Rule("TAX_LEGAL_ADVICE", r"\b(?:never|won'?t|will\s+not|don'?t)\s+(?:have\s+to\s+)?(?:pay|owe)\s+(?:any\s+)?(?:taxes?|income\s+tax)\b", None, _TAX,
         "Say \"talk to a tax professional about how this works for you.\""),
    Rule("TAX_LEGAL_ADVICE", r"\bavoid\s+(?:paying\s+)?(?:all\s+)?(?:taxes|the\s+irs|income\s+tax(?:es)?)\b", None, _TAX,
         "Say \"talk to a tax professional about how this works for you.\""),
    Rule("TAX_LEGAL_ADVICE", r"\btax\s+shelter\b|\btax[- ]deductible\b|\bwrite\s+(?:it|this|that)\s+off\b|\byou\s+can\s+deduct\b", None, _TAX,
         "Say \"talk to a tax professional about how this works for you.\""),
    Rule("TAX_LEGAL_ADVICE", r"\byou\s+(?:should|need\s+to|have\s+to|must)\s+(?:set\s+up|create|get|make|start|form)\s+(?:a|an|your)\s+(?:living\s+|revocable\s+|irrevocable\s+)?(?:trust|will|llc|power\s+of\s+attorney|estate\s+plan)\b", None, _LEGAL,
         "Say \"an attorney can help you decide what you need.\""),
    Rule("TAX_LEGAL_ADVICE", r"\byou\s+don'?t\s+need\s+(?:a|an)\s+(?:will|lawyer|attorney|trust)\b", None, _LEGAL,
         "Say \"an attorney can help you decide what you need.\""),
    # recruiting income claims (the rewrite keeps the sentence's own person: "Our agents build a business at
    # their own pace", "You can build a business at your own pace")
    Rule("INCOME_CLAIM", r"\b(?P<verb>make|makes|making|made|earn|earns|earning|earned|bring(?:s|ing)?\s+in|brought\s+in|pull(?:s|ing)?\s+in|pulled\s+in|clear(?:s|ing|ed)?|hit(?:s|ting)?|averag(?:e|es|ed|ing)|take(?:s)?\s+home|taking\s+home|took\s+home|net(?:s|ting|ted)?|gross(?:es|ing|ed)?)\s+(?:up\s+to\s+|over\s+|at\s+least\s+|an\s+extra\s+|a\s+|more\s+than\s+)?(?:(?:\$\s?\d[\d,.]*\s*(?:k|grand|m)?|\d[\d,.]*\s*(?:k|grand|thousand|million|dollars)\b)\+?(?:\s*(?:a|per|/|every|each)\s*(?:month|mo|week|wk|year|yr|day|hour|hr)\b)?|(?:six|6|seven|7)[- ]figures?(?:\s+incomes?)?)(?!\s*(?:in\s+)?(?:monthly\s+)?payments?)",
         lambda m: _build_business(m), _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\b(?:agents?|guys?|gals?|reps?|recruits?|teammates?|she|he|they)\b[^.!?\n]{0,80}"
         r"\b(?:made|cleared|earned|hit|pulled\s+in|brought\s+in|banked|took\s+home)\s+"
         r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
         r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|a\s+hundred)"
         r"\s+(?:grand|thousand|figures)\b", None, _INCOME, "Talk about training and support instead.", context="recruiting"),
    Rule("INCOME_CLAIM", r"(?:\b(?:an?|the)\s+)?\b(?:six|6|seven|7)[- ]figure\s+(?:incomes?|earnings?|pay|salary|salaries|business(?:es)?|careers?)(?:\s+potential)?\b",
         lambda m: "a business of " + _own(m) + " own", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\b(?:six|6|seven|7)[- ]figure\s+(?P<noun>agents?|producers?|earners?|teams?)\b",
         lambda m: "growing " + ("agents" if m.group("noun").lower().startswith(("producer", "earner")) else m.group("noun").lower()),
         _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\$\s?\d[\d,.]*\s*(?:k|grand)?\+?\s*(?:a|per|/)\s*(?:month|mo|week|wk|year|yr|day)\b",
         lambda m: "pay that depends on " + _own(m) + " own results", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\b(?:unlimited|uncapped|limitless|no[- ]limit)\s+(?:income|earnings?|earning|pay|commissions?)(?:\s+potential)?\b",
         lambda m: "pay based on " + _own(m) + " own results", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\b(?:(?P<with>with)\s+)?(?:there'?s\s+|there\s+is\s+)?no\s+(?:income|earnings?|pay|commissions?)\s+(?:cap|ceiling|limit)s?\b"
                         r"|\bno\s+(?:cap|ceiling|limit)\s+on\s+(?:your\s+|their\s+|what\s+you\s+(?:can\s+)?)?(?:income|earnings?|pay|commissions?|earn|make)\b",
         lambda m: ("with pay based on " if m.group("with") else "pay depends on ") + _own(m) + " own results", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\b(?:(?P<verb>earn|earns|earning|make|makes|making|build|builds|building|create|creates|creating|generate|generates|generating)\s+)?(?:passive|residual)\s+income\b",
         lambda m: _build_business(m) if m.group("verb") else "pay based on " + _own(m) + " own results", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\bfinancial\s+freedom\b", lambda m: "more control over " + _own(m) + " schedule", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\breplace\s+your\s+(?:full[- ]time\s+)?(?:income|salary|paycheck)\b", "build something of your own", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\bquit\s+your\s+(?:9[- ]to[- ]5|nine[- ]to[- ]five|day\s+job|job)\b", "grow at your own pace", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\bget\s+rich\b", "build a business", _INCOME, context="recruiting"),
    Rule("INCOME_CLAIM", r"\bguaranteed\s+(?:income|pay|salary|paycheck)\b", "training and support", _INCOME, context="recruiting"),
    # Whatever income talk is left has no safe rewrite.
    Rule("INCOME_CLAIM", r"\b(?:six|6|seven|7)[- ]figures?\b|\bsky'?s\s+the\s+limit\b|\b(?:high|huge|big|massive|serious|life[- ]changing)\s+(?:incomes?|paychecks?|earnings|commissions|money)\b",
         None, _INCOME, "Take the income talk out. Talk about the training, the support and the schedule instead.",
         severity="blocked", context="recruiting"),
    Rule("UNLICENSED_ACTIVITY", r"\b(?:start\s+selling|sell|quote|write\s+policies)\s+(?:before|without)\s+(?:you'?re\s+|being\s+)?(?:your\s+|a\s+)?licen[cs](?:e|ed)\b|\bno\s+licen[cs]e\s+(?:needed|required)\b", None,
         "Unlicensed recruits can't sell, quote or give advice.", "Say they'll start selling once they're licensed and appointed.", context="recruiting"),
]

# Income claims outside recruiting: only the opportunity-style phrasing
# ("you could make $10k a month"), never "if you make $60,000 a year".
_INCOME_ANYWHERE = Rule(
    "INCOME_CLAIM",
    r"(?P<pre>(?:^|[.!?\n]\s*|\byou\s+(?:could|can|will)\s+|\byou'll\s+|\bagents\s+|\bi\s+|\bwe\s+))"
    r"(?P<claim>(?P<verb>make|earn)\s+(?:up\s+to\s+|over\s+)?\$\s?\d[\d,.]*\s*(?:k|grand)?\+?\s*(?:a|per|/)\s*(?:month|mo|week|wk|year|yr)\b)",
    lambda m: _build_business(m), _INCOME,
)

_RECRUIT_CUES = re.compile(
    r"\b(?:join\s+(?:my|our)\s+team|we'?re\s+hiring|now\s+hiring|hiring\s+agents|become\s+an?\s+(?:licensed\s+)?(?:insurance\s+)?agent|"
    r"get\s+(?:your\s+)?(?:insurance\s+)?licen[cs]ed|career\s+(?:opportunity|change)|business\s+opportunity|recruit(?:ing)?|"
    r"build\s+your\s+(?:own\s+)?(?:team|agency|business)|be\s+your\s+own\s+boss|work\s+from\s+(?:home|anywhere)|side\s+hustle|"
    r"(?:with|on|join)\s+(?:my|our)\s+(?:team|agency)|(?:our|my|new)\s+agents\s+(?:earn|make|made|earned)|"
    r"(?:in\s+)?your\s+first\s+(?:year|month|90\s+days)\s+(?:as\s+an?\s+agent|with\s+(?:us|our|my))|agents\s+(?:earn|make))\b",
    re.I,
)


def is_recruiting(text: str, purpose: str) -> bool:
    return purpose == "recruiting" or bool(_RECRUIT_CUES.search(text or ""))


# IUL described as an investment.
_IUL_WORDS = re.compile(r"\b(?:iuls?|indexed?\s+universal\s+life|indexed\s+ul)\b", re.I)
_INVEST_NEG = re.compile(r"\b(?:not|isn'?t|aren'?t|never|no)\s+(?:an?\s+|a\s+kind\s+of\s+)?(?:\w+\s+)?investments?\b|\bnot\s+(?:a\s+)?(?:security|securities)\s+or\s+(?:an?\s+)?investments?\b", re.I)
# Hype in front of "investment" goes with it: "a fantastic investment" becomes "a life insurance policy with
# cash value", not "a fantastic life insurance policy". The plain words are the safe ones.
_PUFF = (r"(?:(?:really|truly|very|so|such\s+an?|an?\s+absolutely|absolutely|super)\s+)?"
         r"(?:fantastic|great|amazing|awesome|incredible|excellent|wonderful|smart|perfect|terrific|outstanding|unbeatable|"
         r"ideal|brilliant|solid|superb|phenomenal|best|safest|safe|wise|savvy|killer|unbelievable|top|top-notch|no-brainer)\s+")
_IUL_SWAPS = [
    (re.compile(r"\b(?:" + _PUFF + r")?investment\s+(?:vehicles?|accounts?|products?|strateg(?:y|ies)|tools?|plans?|options?)\b", re.I), "life insurance policy with cash value"),
    (re.compile(r"\b(?:" + _PUFF + r")?investments\b", re.I), "life insurance policies with cash value"),
    (re.compile(r"\b(?:" + _PUFF + r")?investment\b", re.I), "life insurance policy with cash value"),
    (re.compile(r"\binvesting\s+in\b", re.I), "considering"),
    (re.compile(r"\binvested\s+in\s+the\s+(?:stock\s+)?market\b", re.I), "tied to a market index"),
    (re.compile(r"\binvests?\s+in\s+the\s+(?:stock\s+)?market\b", re.I), "is tied to a market index"),
    (re.compile(r"\binvested\s+in\b", re.I), "chose"),
    (re.compile(r"\binvest\s+in\b", re.I), "consider"),
]


def fix_iul_investment(text: str) -> Tuple[str, List[dict]]:
    if not text or not _IUL_WORDS.search(text):
        return text, []
    changed = False
    parts = re.split(r"(?<=[.!?\n])", text)
    out = []
    for sentence in parts:
        if _IUL_WORDS.search(sentence) and re.search(r"\binvest", sentence, re.I) and not _INVEST_NEG.search(sentence):
            new = sentence
            for rx, repl in _IUL_SWAPS:
                new = rx.sub(lambda m, r=repl: _match_case(m.group(0), r), new)
            new = re.sub(r"\b([Aa])n(\s+life\s+insurance)", r"\1\2", new)  # "an amazing investment" -> "a life insurance policy"
            if new != sentence:
                changed = True
            sentence = new
        out.append(sentence)
    if not changed:
        return text, []
    return "".join(out), [_finding("IUL_INVESTMENT", "fixed", _IUL,
                                   "Talk about it as life insurance with cash value that can grow, and use the carrier illustration.")]


CARRIER_ABBREVIATIONS = {
    r"\bMOO\b": "Mutual of Omaha",
    r"\bTransAm\b": "Transamerica",
    r"\bAmAm\b": "American-Amicable",
    r"\bNLG\b": "National Life Group",
    r"\bLGA\b": "Legal & General America",
    r"\bF&G\b(?!\s+Annuities)": None,  # F&G is the company's own name; leave it
}


def fix_carrier_names(text: str) -> Tuple[str, List[dict]]:
    if not text:
        return text, []
    out, hits = text, []
    for pat, full in CARRIER_ABBREVIATIONS.items():
        if full is None:
            continue
        rx = re.compile(pat)
        if rx.search(out):
            hits.append(full)
            out = rx.sub(full, out)
    if not hits:
        return text, []
    return out, [_finding("CARRIER_NAME", "fixed", "I spelled out the carrier name (" + ", ".join(hits) + "). Ads and messages need the full name.", "")]


def _replace_match(m: "re.Match", repl) -> str:
    """Replace the whole match, or only the "claim" group when there is one."""
    value = repl(m) if callable(repl) else repl
    if "claim" in m.re.groupindex:
        pre = m.group(0)[: m.start("claim") - m.start(0)]
        return pre + _match_case(m.group("claim"), value)
    return _match_case(m.group(0), value)


def apply_rules(text: str, purpose: str, recruiting: bool, channel: str = "") -> Tuple[str, List[dict]]:
    """Banned claims, income claims and tax wording. Returns (text, findings)."""
    findings: List[dict] = []
    if not text:
        return text, findings
    out = text
    seen = set()
    rules = list(BANNED_RULES)
    if not recruiting:
        rules.append(_INCOME_ANYWHERE)
    for rule in rules:
        if rule.context == "recruiting" and not recruiting:
            continue
        if rule.channels is not None and channel not in rule.channels:
            continue
        matches = [m for m in rule.re.finditer(out) if rule.hits(m)]
        if not matches:
            continue
        first = matches[0]
        found = first.group("claim") if "claim" in rule.re.groupindex else first.group(0)
        dropped = False
        if rule.drop:
            new = drop_matches(out, lambda t, r=rule: next((m for m in r.re.finditer(t) if r.hits(m)), None))
            if new != out and not any(rule.hits(m) for m in rule.re.finditer(new)):
                out, dropped = new, True
        if rule.repl is not None and not dropped:
            first_new = _match_case(found, rule.repl(first) if callable(rule.repl) else rule.repl)
            out = rule.re.sub(lambda m, r=rule: _replace_match(m, r.repl) if r.hits(m) else m.group(0), out)
        key = (rule.code, rule.message, rule.severity)
        if key in seen:
            continue
        seen.add(key)
        if dropped:
            fix = "I took out \"%s\". Only say what's true today, like \"the carrier decides after underwriting\"." % found.strip()
        else:
            fix = rule.fix.replace("{found}", found.strip()) if rule.fix else \
                ("I changed \"" + found.strip() + "\" to \"" + first_new.strip() + "\"." if rule.repl is not None else "")
        findings.append(_finding(rule.code, rule.severity, rule.message, fix, found=found.strip()))
    income = next((f for f in findings if f["code"] == "INCOME_CLAIM" and f["severity"] == "fixed"), None)
    if income is not None and not _RESULTS_VARY.search(out):
        # An income claim taken out of recruiting copy leaves the honest line in its place.
        body = out.rstrip()
        out = body + ("" if body[-1:] in (".", "!", "?") else ".") + " " + RESULTS_VARY_LINE
        income["fix"] = (income["fix"] + " " if income["fix"] else "") + "I added \"%s\"" % RESULTS_VARY_LINE
    out, f = _drop_outcomes(out)
    findings += f
    out, taken = _drop_tax_free(out)
    if taken:
        findings.append(_finding("TAX_LEGAL_ADVICE", "fixed",
                                 _TAX + " Calling it \"tax-advantaged\" would still be a tax claim, so I took the claim out.",
                                 "I took out \"%s\" and added \"%s\"" % (taken[0], TAX_PRO_LINE), found=taken[0]))
    education = any(_tax_free_is_education(m) for m in _TAX_FREE_RE.finditer(out))
    if (taken or education) and not _TAX_PRO.search(out):
        out = (out.rstrip() + " " + TAX_PRO_LINE).strip()
        if not taken:
            findings.append(_finding("TAX_LEGAL_ADVICE", "fixed",
                                     "Saying how taxes work for someone needs a pointer to a tax professional, even when it's general.",
                                     "I added \"%s\"" % TAX_PRO_LINE))
    return out, findings


# ---------------------------------------------------------------- promised returns


_PCT = r"\d+(?:\.\d+)?\s*(?:%|percent\b)"
_NOT_A_RETURN = r"(?!\s*(?:of|off|discount|down|more|less|fewer|cheaper|lower|higher|savings?|commission)\b)"
_RETURN_VERBS = (r"(?:pays?|paying|paid|earns?|earning|earned|returns?|returning|returned|grows?|growing|grew|yields?|yielding|"
                 r"averages?|averaging|averaged|makes?|making|made|gets?|getting|got|gives?|giving|credits?|crediting|credited|"
                 r"gains?|gaining|gained|sees?|seeing|receives?|receiving|delivers?|delivering)")
_PROMISES = [
    # "guaranteed to earn 8% a year", "guaranteed 8%", "guarantees you 6%"
    re.compile(r"\bguarantee(?:d|s)?(?!\s+(?:issue|acceptance|insurability|universal|whole|level|death))\s+(?:to\s+|you\s+|you'll\s+)?(?:[a-z']+\s+){0,3}?" + _PCT + _NOT_A_RETURN, re.I),
    # "8% guaranteed", "8% a year, guaranteed"
    re.compile(_PCT + r"(?:\s+(?:a|per|each|every)\s+year|\s+annually|\s+yearly)?,?\s+(?:is\s+|are\s+)?guaranteed\b", re.I),
    # "pays 8% a year", "earns 7%", "you'll get 8%"
    re.compile(r"\b" + _RETURN_VERBS + r"\s+(?:you\s+|out\s+|back\s+|in\s+)?(?:up\s+to\s+|over\s+|at\s+least\s+|about\s+|around\s+|roughly\s+|nearly\s+|almost\s+|"
               r"an?\s+(?:average\s+(?:of\s+)?|solid\s+|steady\s+|easy\s+)?|consistent(?:ly)?\s+|steady\s+|like\s+)?" + _PCT + _NOT_A_RETURN, re.I),
    # "a return of 8%", "growth of 7%", "interest of 5%", "crediting rate of 6%"
    re.compile(r"\b(?:returns?|growth|gains?|yield|interest|earnings?|crediting\s+rate|credited\s+rate)\s+(?:of\s+|at\s+|around\s+|up\s+to\s+|averag(?:e|ing)\s+|near(?:ly)?\s+)" + _PCT + _NOT_A_RETURN, re.I),
]
# "8% a year" on its own, when the text is about a product's growth
_PER_YEAR = re.compile(_PCT + r"\s+(?:a|per|each|every)\s+year\b|" + _PCT + r"\s+(?:annually|yearly)\b", re.I)
_PRODUCT_GROWTH = re.compile(r"\b(?:iuls?|indexed|annuit\w*|cash\s+value|myga|fia|whole\s+life|universal\s+life|returns?|growth|grows?|earns?|interest|invest\w*)\b", re.I)
_NOT_GROWTH = re.compile(r"\b(?:premiums?|prices?|costs?|bills?|inflation|taxes|raise|salary|wages?|discount)\b", re.I)
_ANNUITY_CONTRACT = re.compile(r"\b(?:myga|fixed(?:[- ]rate)?\s+annuit\w*|multi[- ]year\s+guarantee\w*|fixed\s+indexed\s+annuit\w*|annuit\w*)\b", re.I)
_GUARANTEE_PERIOD = re.compile(r"\bfor\s+(?:the\s+)?(?:first\s+)?\d+\s+years?\b|\b\d+[- ]years?\s+(?:term|period|guarantee)\b|\bguarantee\s+period\b", re.I)
_INDEX_WORDS = re.compile(r"\b(?:iuls?|indexed|index|s&p|market|stock)\b", re.I)


_IUL_WORDS = re.compile(r"\biul\b|\bindexed\s+universal\b|\bindex(?:ed)?\s+(?:life|policy|account|strategy|crediting)\b", re.I)


def _is_contract_rate(sentence: str) -> bool:
    return bool(_ANNUITY_CONTRACT.search(sentence) and _GUARANTEE_PERIOD.search(sentence) and not _INDEX_WORDS.search(sentence))


def _promise_matches(text: str) -> List[Tuple["re.Match", bool]]:
    """Every promised-return match in order, each with True when it's an annuity contract rate (a warn, not a promise)."""
    found = []
    for rx in _PROMISES:
        for m in rx.finditer(text):
            found.append((m, _is_contract_rate(_sentence_of(m))))
    for m in _PER_YEAR.finditer(text):
        sentence = _sentence_of(m)
        if _PRODUCT_GROWTH.search(text) and not _NOT_GROWTH.search(sentence):
            found.append((m, _is_contract_rate(sentence)))
    found.sort(key=lambda x: x[0].start())
    return found


def drop_promises(text: str) -> str:
    """Take out each clause that promises a return (the number goes with it). Contract rates are left for the agent."""
    if not text:
        return text
    return drop_matches(text, lambda t: next((m for m, contract in _promise_matches(t) if not contract), None))


def scan_promises(text: str) -> List[dict]:
    """Promised returns: "guaranteed to earn 8% a year", "pays 8% a year", "you'll get 8%".

    No one can promise a return, and a percentage reads as one. There's no
    safe rewrite for a number, so it's blocked and the reviewer rewrites it.
    One honest exception is a warn: a fixed annuity's contract rate with its
    guarantee period ("this MYGA guarantees 5.1% a year for 5 years"), which
    the agent can say exactly as the carrier states it.
    """
    if not text:
        return []
    matches = _promise_matches(text)
    hits: List[Tuple[str, str]] = [(m.group(0).strip(), _sentence_of(m)) for m, _ in matches]
    if not hits:
        return []
    contract = [(m.group(0).strip(), _sentence_of(m)) for m, is_contract in matches if is_contract]
    promises = [h for h in hits if h not in contract]
    out = []
    if promises:
        iul = _IUL_WORDS.search(text) is not None
        out.append(_finding(
            "BANNED_CLAIM", "blocked",
            "This promises a return (\"" + promises[0][0] + "\"). No one can promise a return, and a percentage reads as one."
            + (" An IUL's credited interest follows a market index, with a cap on the top and a floor on the bottom, so the return can't be promised."
               if iul else ""),
            "Take the number out. Say the cash value can grow, and show the carrier's illustration, which calls it an illustrated rate, not a promise.",
            found=promises[0][0]))
    elif contract:
        out.append(_finding(
            "BANNED_CLAIM", "warn",
            "This states an annuity rate (\"" + contract[0][0] + "\"). That's fine only if it's the contract's guaranteed rate, said exactly the way the carrier says it, with the guarantee period.",
            "Check the rate and the years against the carrier's rate sheet. If it isn't a contract guarantee, take the number out.",
            found=contract[0][0]))
    return out


# ---------------------------------------------------------------- asking for private numbers


_SENS_ITEM = (r"(?P<item>ssn|ss\s*#|social\b(?!\s+media)(?:\s+security)?(?:\s+(?:number|no\.?|#|card|num))?|"
              r"bank(?:ing)?\s+(?:account|info(?:rmation)?|details|number|routing)(?:\s+(?:number|info|details|and\s+routing(?:\s+numbers?)?))?|"
              r"(?:checking|savings)\s+account(?:\s+number)?|account\s+(?:and\s+routing\s+)?numbers?|"
              r"routing(?:\s+(?:and\s+account\s+)?(?:number|no\.?|#)s?)?|(?:credit|debit)\s+card(?:\s+(?:number|info|details))?|card\s+(?:number|details)|"
              r"driver'?s?\s+licen[cs]e(?:\s+(?:number|no\.?|#))?|(?:photo\s+|state\s+|government\s+)?id\b(?:\s+(?:card|number))?|passport(?:\s+number)?|"
              r"medicare\s+(?:number|card|id)|green\s+card)")
_COPY_OF = r"(?:a\s+(?:photo|picture|pic|copy|scan|screenshot)\s+of\s+)?"
_SEND_VERBS = (r"\b(?:send|text|email|e-mail|message|dm|whatsapp|share|give|provide|forward|reply\s+with|respond\s+with|type(?:\s+in|\s+out)?|"
               r"snap|upload|attach|drop|shoot)\s+(?:me\s+|us\s+|over\s+|it\s+|along\s+|back\s+){0,2}" + _COPY_OF + r"(?:your|ur|the|their|his|her)\s+")
_ASK_VERBS = (r"\b(?:i|we)(?:'ll|'d|\s+will|\s+would|\s+just|\s+still|\s+also|\s+only)*\s+(?:need|want|require|have\s+to\s+(?:get|see|collect)|must\s+(?:get|have|see))\s+"
              r"(?:to\s+(?:get|see|have|collect)\s+)?" + _COPY_OF + r"(?:your|ur)\s+"
              r"|\b(?:can|could|may)\s+(?:i|we)\s+(?:get|have|grab|see)\s+" + _COPY_OF + r"(?:your|ur)\s+"
              r"|\b(?:please|can\s+you|could\s+you)\s+(?:confirm|verify)\s+(?:your|ur)\s+"
              r"|\bwhat(?:'s|\s+is)\s+(?:your|ur)\s+")
_SEND_REQ = re.compile(_SEND_VERBS + _SENS_ITEM, re.I)
_ASK_REQ = re.compile("(?:" + _ASK_VERBS + ")" + _SENS_ITEM, re.I)
_NEGATED = re.compile(r"\b(?:never|don'?t|do\s+not|won'?t|will\s+not|no\s+need\s+to|not|nobody)\b", re.I)
_SAFE_PLACE = re.compile(r"\b(?:on\s+(?:the|our|a|your)\s+(?:call|phone|zoom|video|appointment)|by\s+phone|over\s+the\s+phone|in\s+person|"
                         r"when\s+we\s+(?:meet|talk|speak)|(?:secure|carrier'?s?)\s+(?:portal|site|application|link|app|form)|handy|ready|bring)\b", re.I)


def _item_words(item: str) -> str:
    i = item.lower()
    if i.startswith(("ssn", "ss", "social")):
        return "their Social Security number"
    if "card" in i and "green" not in i:
        return "their card number"
    if i.startswith(("bank", "checking", "savings", "account", "routing")):
        return "their bank details"
    if i.startswith("medicare"):
        return "their Medicare number"
    return "their ID"


def _request_match(text: str, channel: str) -> Optional["re.Match"]:
    """The first written request for an SSN, bank details or ID, or None."""
    if not text or channel == "call":
        return None
    for rx, strong in ((_SEND_REQ, True), (_ASK_REQ, False)):
        for m in rx.finditer(text):
            near = " ".join(re.findall(r"[A-Za-z']+", _before_in_sentence(m))[-5:])
            if _NEGATED.search(near) or _NEGATED.search(m.group(0)):
                continue
            if not strong and _SAFE_PLACE.search(_sentence_of(m)):
                continue
            return m
    return None


def drop_requests(text: str, channel: str) -> str:
    """Take out each clause that asks for an SSN, bank details or ID in writing."""
    return drop_matches(text, lambda t: _request_match(t, channel))


def scan_requests(text: str, channel: str) -> List[dict]:
    """Asking for an SSN, bank details or ID in writing: "text me your SSN", "we just need your social".

    Asking invites them to send it back the same way, where it isn't safe.
    "Have your ID handy for our call" and "never text me your SSN" are fine.
    """
    m = _request_match(text, channel)
    if m is None:
        return []
    what = _item_words(m.group("item"))
    return [_finding(
        "SENSITIVE_DATA", "blocked",
        "This asks them for " + what + " in " + _a(_channel_word(channel)) + ". That invites them to send it back the same way, where it isn't safe.",
        "Take the request out. The person types it into the carrier's secure application themselves; you can stay on a call to help while they do. Never take it by call, text or email. For example: \"When you're ready, the carrier's secure page will ask for the last few details. I'm happy to stay on the phone while you fill it in.\"",
        found=m.group(0).strip())]


def asks_for_sensitive(text: str, channel: str) -> bool:
    """True when the text asks for an SSN, bank details or ID in writing."""
    return _request_match(text, channel) is not None


# Once a request for private details is taken out, a follow-up like "Can you text it to me?" is left
# asking them to send it back the same way. It goes too.
_ORPHAN_ASK = re.compile(
    r"\b(?:can|could|would)\s+you\s+(?:please\s+|just\s+)?(?:text|send|email|e-mail|message|dm|shoot|forward|reply\s+with)\s+"
    r"(?:it|that|them|those|this|the\s+numbers?|the\s+digits)\b(?:\s+(?:over|to\s+me|to\s+us|my\s+way|back|along))?"
    r"|\b(?:please\s+)?(?:text|send|email|shoot|forward)\s+(?:it|that|them|those|this)\s+(?:over|to\s+me|to\s+us|my\s+way|along|back)\b"
    r"|\breply\s+(?:back\s+)?with\s+(?:it|that|them|those|this|the\s+numbers?|the\s+digits)\b"
    r"|\b(?:text|send|email)\s+me\s+(?:the\s+)?(?:numbers?|digits|last\s+four|info)\b",
    re.I)


def _orphan_match(text: str) -> Optional["re.Match"]:
    for m in _ORPHAN_ASK.finditer(text or ""):
        near = " ".join(re.findall(r"[A-Za-z']+", _before_in_sentence(m))[-4:])
        if _NEGATED.search(near):
            continue  # "please don't send it over text" is the safe advice
        return m
    return None


def drop_orphan_asks(text: str) -> str:
    return drop_matches(text, _orphan_match)


def scan_orphan_asks(text: str, channel: str) -> List[dict]:
    """After a request for private details came out, anything still asking them to send "it" back."""
    if channel == "call":
        return []
    m = _orphan_match(text)
    if m is None:
        return []
    return [_finding(
        "SENSITIVE_DATA", "blocked",
        "This still asks them to send something back (\"%s\"), right after asking for private details. "
        "They'd send it the same way, where it isn't safe." % m.group(0).strip(),
        "Take that line out too. The person enters it on the carrier's secure application themselves.",
        found=m.group(0).strip())]


# Saying the agent (or Claude) will sign or finish the application for the client. The client signs
# their own application, and the last steps (their identity details and e-signature) are theirs.
_MODAL = r"(?:'ll|’ll|'d|\s+will|\s+would|\s+can|\s+could|'m\s+going\s+to|\s+am\s+going\s+to|'re\s+going\s+to|\s+are\s+going\s+to)?"
_AGENT_ACTION = re.compile(
    r"\b(?:i|we)" + _MODAL + r"\s+(?:just\s+|go\s+ahead\s+and\s+)?(?:e-?sign|sign)\b(?!\s+up)[^.!?\n]{0,30}?"
    r"\b(?:for\s+you|on\s+your\s+behalf|in\s+your\s+name|for\s+him|for\s+her|for\s+them)\b"
    r"|\b(?:i|we)" + _MODAL + r"\s+(?:just\s+|go\s+ahead\s+and\s+)?sign\s+your\s+name\b"
    r"|\b(?:i|we)" + _MODAL + r"\s+(?:just\s+|go\s+ahead\s+and\s+)?(?:finish|complete|finalize|wrap\s+up|fill\s+out|fill\s+in)\s+(?:up\s+)?"
    r"(?:your|his|her|their|the\s+rest\s+of\s+your|the\s+rest\s+of\s+the)\s+(?:app|application|e-?app|paperwork)s?\b"
    r"(?!\s+(?:with\s+(?:you|him|her|them)|together))"
    r"|\bsubmit\s+(?:the|my)\s+(?:application|e-?app)\s+(?:for\s+me|on\s+my\s+behalf)\b",
    re.I)


def drop_agent_actions(text: str) -> str:
    return drop_matches(text, lambda t: _AGENT_ACTION.search(t))


def scan_agent_actions(text: str) -> List[dict]:
    m = _AGENT_ACTION.search(text or "")
    if m is None:
        return []
    return [_finding(
        "AGENT_ONLY_ACTION", "blocked",
        "This says you'll sign or finish the application for them (\"%s\"). The client signs their own application, "
        "and the last steps, like their identity details and e-signature, are theirs to do." % m.group(0).strip(),
        "Take it out. Say what's left for them and offer to help, for example: \"The last step is yours on the carrier's "
        "secure site. Want to go through it together on a quick call?\"",
        found=m.group(0).strip())]


# "Good news" with the news taken out: "Hi Elena, good news." or "Good news: your rate is an estimate".
_GN = r"(?:good|great|exciting|awesome|wonderful|happy)\s+news"
_GN_TRAILING = re.compile(r",\s*" + _GN + r"\s*(?=[.!?]|$)", re.I)
_GN_ALONE = re.compile(r"(^|[.!?\n]\s*)" + _GN + r"\s*[.!:]*\s*$", re.I)
_GN_AFTER_GREETING = re.compile(r"(?P<g>\b(?:hi|hey|hello|dear)\s+[^,.!?\n]{1,30}?),\s*" + _GN + r"\s*[:,!\-–—]+\s*", re.I)
_GN_LEAD = re.compile(r"(?P<pre>^|[.!?\n]\s*)" + _GN + r"\s*[:,!\-–—]+\s*(?P<next>[A-Za-z])", re.I)


def tidy_good_news(text: str, lead_ins: bool) -> str:
    """Take out a "good news" that has nothing left to announce.

    Always: a bare "good news" at the end of a sentence or the message. With
    lead_ins (a promise was taken out or rewritten), also a "Good news:" in
    front of what's left, since that news was the promise.
    """
    if not text or not re.search(_GN, text, re.I):
        return text
    out = _GN_TRAILING.sub("", text)
    out = _GN_ALONE.sub(lambda m: m.group(1), out)
    if lead_ins:
        out = _GN_AFTER_GREETING.sub(lambda m: m.group("g") + ", ", out)
        out = _GN_LEAD.sub(lambda m: m.group("pre") + m.group("next").upper(), out)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    return out


_GREETING = re.compile(r"^\s*(?:hi|hey|hello|dear|good\s+(?:morning|afternoon|evening))\b[^,.!?\n]*[,.!?]?\s*", re.I)
_BOILERPLATE = [TAX_PRO_LINE, "Reply STOP to opt out.", RESULTS_VARY_LINE]


def not_sendable(text: str) -> str:
    """Why a suggested rewrite can't be sent as it is, or "".

    A placeholder like "[removed for privacy]" isn't something to send, and a
    suggestion that's only a greeting (plus a standard line) says nothing.
    """
    if not text:
        return ""
    if REDACTED in text or re.search(r"\[(?:removed|redacted)[^\]]*\]", text, re.I):
        return "It still has a placeholder where something was taken out."
    rest = _GREETING.sub("", text, count=1)
    for line in _BOILERPLATE:
        rest = rest.replace(line, " ")
    if len(re.findall(r"[A-Za-z][A-Za-z']+", rest)) < 3:
        return "Once the problem is taken out, there's almost nothing left to say."
    return ""


# ---------------------------------------------------------------- does it read as selling? (decision D16)

# Words that offer coverage, a quote or a price. A message marked service, reminder or education that says
# these is checked as a sales message (review round 2). "Your premium is due" or "your new policy arrived"
# is service and stays service.
_SALES_CUES = re.compile(
    r"\b(?:free\s+)?quotes?\b(?!\s+of\s+the\s+(?:day|week))"
    r"|\bwant\s+me\s+to\s+(?:run|price|look\s+at\s+(?:some\s+)?(?:options|plans|rates))\b"
    r"|\b(?:run|get|send|give)\s+(?:you\s+)?(?:a\s+|some\s+)?(?:new\s+)?(?:numbers|price|pricing|rates?)\b"
    r"|\b(?:low|lower|great|good|better|best|new|today'?s|special|competitive|affordable|cheap)\s+(?:rates?|prices?|pricing|premiums?)\b"
    r"|\brates?\s+(?:are|is)\s+(?:low|great|good|down|better)\b|\brates?\s+(?:as\s+low\s+as|start(?:ing)?\s+at)\b"
    r"|\bget\s+(?:you\s+)?covered\b|\bsign\s+(?:you\s+)?up\b|\bapply\s+(?:now|today|online|for\s+(?:a|the|coverage|this))\b"
    r"|\benroll\s+(?:now|today|in\s+(?:a|the|this|coverage))\b"
    r"|(?<!\byour\s)\b(?:a\s+)?(?:new|bigger|another|second|additional|extra|better)\s+(?:life\s+)?(?:policy|plan|coverage)\b"
    r"|\bmore\s+coverage\b|\bcoverage\s+options\b|\badd\s+(?:more\s+|some\s+)?coverage\b|\bincrease\s+(?:your\s+)?coverage\b"
    r"|\bsave\s+you\b|\bsave\s+(?:money|on\s+your)\b|\blower\s+your\s+(?:rate|premium|payment|bill)\b"
    r"|\b(?:buy|purchase)\s+(?:a\s+|more\s+|some\s+)?(?:policy|plan|coverage|insurance)\b"
    r"|\boffer\s+(?:you\s+)?(?:a\s+)?(?:quote|plan|policy|coverage|deal)\b|\bspecial\s+(?:offer|deal)\b"
    # Spanish (round 9): "su cotización", "le cotizo", "cotizarle", "precios bajos", "más cobertura", "solicite hoy"
    r"|\bcotizaci[oó]n(?:es)?\b|\bcotiza(?:r|rle|rte|rles|rlo|rla)?\b|\b(?:le|les|te)\s+cotizo\b"
    r"|\b(?:precios?|tarifas?|primas?)\s+(?:m[aá]s\s+)?(?:baj[oa]s?|especiales?|econ[oó]mic[oa]s?|accesibles?)\b"
    r"|\bm[aá]s\s+cobertura\b|\b(?:nueva|otra)\s+p[oó]liza\b|\bsolicite\s+(?:hoy|ahora|ya)\b",
    re.I)


# A sales word right after a negation in the same clause isn't selling: "I can't give you a quote",
# "this isn't a quote", "not a new policy", "no puedo cotizar". A comma, a full stop or "but" ends the clause
# ("I can't today, but I can run numbers"), and "don't miss", "don't wait", "why not", "won't you" and the like
# still sell. Spanish "no" counts only before a verb that declines ("no puedo", "no estoy autorizada"), so a
# "no obligation quote" or "¿no quiere una cotización?" still sells.
_NEGATION = re.compile(
    r"\b(?:not|never|cannot|can\s+not|unable\s+to|no\s+longer|"
    r"(?:ca|could|wo|would|should|do|does|did|is|are|was|were|have|has|had|must|need|ai)n['’]?t|"
    r"no\s+(?:le\s+|te\s+|les\s+|me\s+)?(?:puedo|podemos|podr[eé]|podr[ií]a|puede|es\s+posible|estoy|tengo\s+licencia|"
    r"cuento\s+con\s+licencia|est[aá]\s+permitido)|nunca|tampoco)\b",
    re.I)
_NEGATION_STILL_SELLS = re.compile(
    r"^\s*(?:miss|wait|delay|forget|hesitate|let|pass|put\s+off|lose|only|just|you|it|that|we|i|"
    r"esperar|esperes|espere|olvide|olvides|pierda|pierdas|deje|dejes)\b", re.I)
_CLAUSE_BREAK = re.compile(r"[.,;:!?¡¿\n()]|\bbut\b|\bhowever\b|\bunless\b|\buntil\b|\bthough\b|\bpero\b|\bsino\b", re.I)

# Words that only name what the person asked for ("your quote request", "you asked about a quote",
# "su solicitud de cotización"). In a note that declines ("I'm not licensed in Ohio, so I can't give you a
# quote"), they don't sell. Anywhere else they still count, so "Re: your quote request: $38 a month" is a quote.
_REQUEST_REF = re.compile(
    r"\b(?:[\w-]+\s+){0,2}quote\s+requests?\b"
    r"|\brequest(?:ed|ing|s)?\s+(?:for\s+)?(?:a\s+|an\s+|some\s+)?(?:[\w-]+\s+){0,2}quotes?\b"
    r"|\b(?:asked|asking|ask|inquired|inquiring|inquiry|question|reaching\s+out)\s+(?:me\s+|us\s+)?(?:for|about)\s+"
    r"(?:a\s+|an\s+|some\s+|your\s+)?(?:[\w-]+\s+){0,2}(?:quotes?|coverage(?:\s+options)?|rates?|prices?|pricing)\b"
    r"|\bsolicitud\s+de\s+cotizaci[oó]n\b|\b(?:pidi[oó]|pregunt[oó]|solicit[oó])\s+(?:por\s+)?(?:una\s+)?cotizaci[oó]n\b",
    re.I)
_DECLINES = re.compile(
    r"\b(?:not|n['’]t)\s+(?:yet\s+)?licensed\b|\bno\s+(?:estoy\s+licenciad[oa]|tengo\s+licencia|cuento\s+con\s+licencia)\b", re.I)


def _negated(text: str, start: int) -> bool:
    """Is the sales word at text[start:] said in the negative ("I can't give you a quote")?"""
    before = text[max(0, start - 60):start]
    breaks = list(_CLAUSE_BREAK.finditer(before))
    if breaks:
        before = before[breaks[-1].end():]
    hits = list(_NEGATION.finditer(before))
    if not hits:
        return False
    neg = hits[-1]
    if len(before[neg.end():].split()) > 5:
        return False  # too far from the sales word to be about it
    if re.search(r"\bwhy\s*$", before[:neg.start()], re.I):
        return False  # "why not get a quote?" sells
    return not _NEGATION_STILL_SELLS.match(before[neg.end():])


def reads_as_sales(text: str) -> str:
    """The words that make this read as a sales message ("a quote", "rates are low", "get covered"), or "".

    A sales word said in the negative ("I can't give you a quote", "I'm not able to quote", "no puedo
    cotizar") doesn't count. In a note that declines like that, words that only name what the person asked
    for ("Re: your quote request", "you asked about a quote") don't count either. A real quote or offer
    anywhere in the message still does."""
    text = text or ""
    cues = list(_SALES_CUES.finditer(text))
    live = [m for m in cues if not _negated(text, m.start())]
    if not live:
        return ""
    declines = len(live) < len(cues) or bool(_DECLINES.search(text))
    if declines:
        asked = [(r.start(), r.end()) for r in _REQUEST_REF.finditer(text)]
        live = [m for m in live if not any(a <= m.start() < b for a, b in asked)]
    return live[0].group(0).strip() if live else ""


# ---------------------------------------------------------------- forms and pages


_FORM_FIELDS = re.compile(
    r"\b(?:social\s+security|ssn|bank\s+account|routing\s+number|account\s+number|driver'?s\s+licen[cs]e|"
    r"medications?|health\s+(?:history|conditions?)|medical\s+history|diagnos[ie]s)\b", re.I)
_UPLOAD = re.compile(r"\bupload\b", re.I)


_BANK_ACCOUNT = re.compile(r"\bbank\s+account\b", re.I)
_ASKS_BEFORE = re.compile(r"(?:\b(?:enter|provide|type|share|send|upload|give\s+(?:us|me)|fill\s+in|attach|confirm|verify)\b[^.!?\n<>]{0,25}"
                          r"|<(?:input|label|select|textarea|option)\b[^>]*|<(?:label|option)\b[^>]*>\s*"
                          r"|\b(?:name|id|placeholder|for)=[\"']?[^\"'\s>]*)$", re.I)
_ASKS_AFTER = re.compile(r"^\s*(?:number|no\.|no\b|#|info(?:rmation)?\b|details\b|and\s+routing)|^\s*:?\s*(?:</label>\s*)?<(?:input|select)|^\s*:\s*_{2,}", re.I)


def _asks_for_bank_account(text: str, m: "re.Match") -> bool:
    """ "Your bank account", "bank account number", a form field: that's asking. "Open a business bank account" isn't."""
    before = text[max(0, m.start() - 40):m.start()]
    after = text[m.end():m.end() + 20]
    return bool(_ASKS_BEFORE.search(before) or _ASKS_AFTER.search(after))


def _form_field_hit(text: str) -> Optional["re.Match"]:
    for m in _FORM_FIELDS.finditer(text):
        if _BANK_ACCOUNT.fullmatch(m.group(0)) and not _asks_for_bank_account(text, m):
            continue  # advice like "open a business bank account" doesn't collect anything
        return m
    return None


def scan_form_page(text: str, channel: str) -> List[dict]:
    if channel not in ("form", "page") or not text:
        return []
    out = []
    hit = _form_field_hit(text)
    if hit:
        asked = hit.group(0).lower()
        if re.match(r"bank|routing|account", asked):
            asked = "bank details (" + asked + ")"
        out.append(_finding("SENSITIVE_DATA", "warn",
                            "This " + _channel_word(channel) + " asks for " + asked + ". Web forms and checklist pages can't collect that.",
                            "Collect it on the carrier's secure application instead, or by phone."))
    if channel == "page" and _UPLOAD.search(text):
        out.append(_finding("SENSITIVE_DATA", "warn", "This page asks people to upload something. Checklist pages can't take uploads.",
                            "Point them to the carrier's portal or ask them to bring it to the meeting."))
    return out


# ---------------------------------------------------------------- one call for everything


def _undisguise(text: str) -> str:
    joined = re.sub(r"(?<![A-Za-z])(?:[A-Za-z] ){4,}[A-Za-z](?![A-Za-z])",
                    lambda m: m.group().replace(" ", ""), text)
    changes = str.maketrans("013457", "oieast")
    return re.sub(r"(?<=[A-Za-z])[013457]+(?=[A-Za-z])", lambda m: m.group().translate(changes), joined)


def check_text(text: str, channel: str, purpose: str, asked_sensitive: bool = False,
               names=None, story_ok: bool = False) -> Tuple[str, List[dict]]:
    """Run every content check on one piece of text. Returns (rewritten, findings).

    asked_sensitive: the text this came from asked for an SSN, bank details or ID
    (used when rechecking a rewrite), so a leftover "Can you text it to me?" counts.
    names: people's names from the agent's records, so a post that names one with a health detail is caught.
    story_ok: the agent confirmed the client's written permission to share their story.
    """
    if not text:
        return text or "", []
    findings: List[dict] = []
    recruiting = is_recruiting(text, purpose)
    out = text
    if channel != "call":
        out, f = scan_sensitive(out, channel)
        findings += f
    health = scan_health(out, channel, names=names, story_ok=story_ok)
    findings += health
    if any(f["severity"] == "blocked" for f in health):
        out = drop_health(out, channel)  # a suggestion only: the result stays blocked
    out, f = fix_iul_investment(out)
    findings += f
    requests = scan_requests(out, channel)
    findings += requests
    if requests:
        out = drop_requests(out, channel)  # a suggestion only: the result stays blocked
        if channel != "call":
            out = drop_orphan_asks(out)  # "Can you text it to me?" has nothing left to point to
    elif asked_sensitive:
        orphans = scan_orphan_asks(out, channel)
        findings += orphans
        if orphans:
            out = drop_orphan_asks(out)
    actions = scan_agent_actions(out)
    findings += actions
    if actions:
        out = drop_agent_actions(out)  # a suggestion only: the result stays blocked
    out, f = apply_rules(out, purpose, recruiting, channel)
    findings += f
    promises = scan_promises(out)
    findings += promises
    if any(f["severity"] == "blocked" for f in promises):
        out = drop_promises(out)  # a suggestion only: the result stays blocked
    out, f = fix_carrier_names(out)
    findings += f
    from . import claims  # second pass for wording the lists above miss (2026-11-22); imported here, it imports this module
    out, f = claims.scan(out, channel, purpose, names=names, story_ok=story_ok, prior=findings)
    findings += f
    if out != text:
        claims = any(f["code"] in ("BANNED_CLAIM", "AGENT_ONLY_ACTION") for f in findings)
        out = tidy_good_news(out, lead_ins=claims)
    findings += scan_form_page(out, channel)
    if not any(f["code"] == "BANNED_CLAIM" for f in findings):
        copy = _undisguise(text)
        if copy != text and any(
                rule.hits(match) for rule in BANNED_RULES if rule.code == "BANNED_CLAIM"
                and (rule.channels is None or channel in rule.channels)
                for match in rule.re.finditer(copy)):
            findings.append(_finding("BANNED_CLAIM", "warn",
                                     "This looks like a promise written with spaces or numbers in place of letters."))
    return out, findings


def _ensure_dict(x) -> Dict:
    return x if isinstance(x, dict) else {}
