"""Shared code for the brand voice: scrubbing personal details, reading the
voice file, style numbers and the strength rule.

Standard library only. Nothing here sends anything anywhere or touches the
network. Used by scripts/cli/ios_voice.py, and the humanizer can import
scrub() and parse_voice_file() from here.

    scrub(text) -> str                  personal details swapped for placeholders
    names_on_file(data_dir) -> list     every person's name the data folder holds (the agent's own left out);
                                        the one reader both the voice tool and the humanizer use
    parse_voice_file(path) -> dict      {"frontmatter": {...}, "sections": {...}, "channels": {...}, ...}
    strength_for(sources, words) -> str starter, good or strong
"""

import math
import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from .records import parse_scalar, split_frontmatter

# ------------------------------------------------------------------ the scrubber

PLACEHOLDERS = ("[email]", "[phone]", "[number]", "[ssn]", "[amount]", "[address]", "[link]", "[name]", "[health]",
                "[date]", "[age]")

# With dashes, spaces or dots (123-45-6789, 123 45 6789, 123.45.6789).
_SSN = re.compile(r"\b\d{3}([.\- \u00a0])\d{2}\1\d{4}\b")
_SSN_LABELED = re.compile(r"(?i:\b(?:ssn|ss#|social security(?: number| no\.?| #)?|social|seguro social))\s*[:#]?\s*"
                          r"(\d{3}[.\- \u00a0]?\d{2}[.\- \u00a0]?\d{4})\b")
_SSN_LAST4 = re.compile(
    r"(?i:\blast\s+(?:four|4)(?:\s+digits)?(?:\s+of\s+(?:his|her|their|my|your|the)\s+(?:ssn|social(?: security)?))?"
    r"(?:\s+(?:are|is|were|was))?\s*:?\s*)\d{4}\b")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_EMAIL_SPELLED = re.compile(r"(?i:\b[a-z0-9._\-]+(?:\s+dot\s+[a-z0-9_\-]+)*\s+(?:at|arroba)\s+[a-z0-9\-]+"
                            r"(?:\s+dot\s+[a-z0-9\-]+)*\s+dot\s+(?:com|net|org|edu|gov|us|me)\b)")
_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>\"')\]]+", re.I)
_LABELED_NUMBER = re.compile(
    r"(?i:\b(?:policy|p[o\u00f3]liza|contract|account|acct|member|case|claim|certificate|cert|application|app|"
    r"medicare|medicaid|mbi|routing|aba|driver'?s license|license|licencia|dl|id|passport|pasaporte)"
    r"(?:\s+(?:number|no\.?|num|id|#))?\s*(?:#|:)?\s*)"
    r"(?=[A-Za-z0-9\-]*\d)([A-Za-z0-9][A-Za-z0-9\-]{3,})")
# Medicare Beneficiary Identifier, with or without its dashes.
_MBI = re.compile(r"(?i)\b[1-9][A-Z][A-Z0-9]\d-?[A-Z][A-Z0-9]\d-?[A-Z]{2}\d{2}\b")
_STREET_WORDS = (r"Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Court|Ct|Boulevard|Blvd|Way|Place|Pl|"
                 r"Circle|Cir|Terrace|Ter|Pike|Highway|Hwy|Parkway|Pkwy|Trail|Trl")
_ADDRESS = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Z][A-Za-z.']*\s+){1,4}(?:" + _STREET_WORDS + r")\b\.?"
    r"(?:,?\s*(?:Apt|Apartment|Unit|Suite|Ste|#)\.?\s*[A-Za-z0-9\-]+)?")
_PO_BOX = re.compile(r"(?i:\bP\.?\s?O\.?\s+Box)\s+\d+")
_STATES = (r"AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
           r"NC|ND|OH|OK|OR|PA|PR|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY")
_CITY_STATE_ZIP = re.compile(
    r"\b(?:[A-Z][A-Za-z.'\-]+\s+){0,3}[A-Z][A-Za-z.'\-]+,\s*(?:" + _STATES + r")\.?\s+\d{5}(?:-\d{4})?\b"
    r"|\b(?:" + _STATES + r")\s+\d{5}(?:-\d{4})?\b"
    r"|(?i:\b(?:zip|zip code|postal code|c[o\u00f3]digo postal)\s*[:#]?\s*)\d{5}(?:-\d{4})?\b")
_PHONE = re.compile(
    r"(?<![\w$])(?:\+?1[\s.\-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}"
    r"(?:\s*(?:x|ext\.?)\s*\d{1,5})?(?!\w)")
_PHONE_INTL = re.compile(r"(?<![\w$])\+\d{1,3}(?:[\s.\-]?\(?\d{1,4}\)?){2,5}(?!\w)")
_AMOUNT = re.compile(
    r"\$\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|K|m|M|million|thousand)\b)?"
    r"|\b\d[\d,]*(?:\.\d+)?\s?(?:dollars|USD|bucks|d[o\u00f3]lares)\b", re.I)
_CODE = re.compile(r"\b(?=[A-Z0-9\-]*\d)[A-Z]{1,5}[\- ]?\d{4,}[A-Z0-9\-]*\b")
# Policy-like codes in any case, and mixed letters and digits (tl48213377, 1EG4TE5MK72).
_CODE_ANY_CASE = re.compile(r"(?i)\b[a-z]{1,5}-?\d{5,}[a-z0-9\-]*\b")
_MIXED_CODE = re.compile(r"\b(?=(?:[A-Za-z\-]*\d){4})(?=(?:[\d\-]*[A-Za-z]){2})[A-Za-z0-9][A-Za-z0-9\-]{5,}\b")
_GROUPED_DIGITS = re.compile(r"\b\d{4}(?:[ \-]\d{4}){2,}\b")
_LONG_DIGITS = re.compile(r"\b\d{6,}\b")

_MONTHS = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
           r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_MESES = r"enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre"
_DATES = (
    re.compile(r"\b\d{4}[\-/.]\d{1,2}[\-/.]\d{1,2}\b"),
    re.compile(r"\b\d{1,2}[\-/.]\d{1,2}[\-/.](?:\d{4}|\d{2})\b"),
    # 11/5 or 3/14 (no year), but not 24/7 or a time like 10:30.
    re.compile(r"(?<![\d/.:])(?!24/7\b)(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])(?![\d/%])"),
    re.compile(r"\b(?:" + _MONTHS + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?\b(?:,?\s+\d{4}\b)?"),
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:" + _MONTHS + r")\b\.?(?:,?\s+\d{4}\b)?"),
    re.compile(r"\b(?:" + _MONTHS + r")\.?,?\s+(?:19|20)\d{2}\b"),
    re.compile(r"(?i:\b\d{1,2}\s+de\s+(?:" + _MESES + r")(?:\s+(?:de|del)\s+\d{4})?\b)"),
    re.compile(r"(?i:\b(?:" + _MESES + r")\s+(?:de|del)\s+(?:19|20)\d{2}\b)"),
    re.compile(r"(?i:\b(?:born|nacid[oa])\s+(?:in\s+|en\s+)?(?:19|20)\d{2}\b)"),
)
# Ages tied to a person. Group "pre" (kept) is the word before the number.
_AGES = (
    re.compile(r"(?P<pre>(?i:\b(?:happy|feliz|her|his|their|my|your|our)\s+))\d{1,3}(?:st|nd|rd|th)\b"),
    re.compile(r"(?P<pre>)(?i:\b\d{1,3}(?:st|nd|rd|th)?\s+(?:birthday|bday|cumplea\u00f1os|cumpleanos))\b"),
    re.compile(r"(?P<pre>)(?i:\b\d{1,3}\s*(?:years?|yrs?)[\s\-]*old)\b"),
    re.compile(r"(?P<pre>(?i:\b(?:my|his|her|their|your|our)\s+(?:[a-z]+\s+)?))\d{1,3}-year-old\b"),
    re.compile(r"(?P<pre>(?i:\b(?:aged?|edad(?: de)?|turn(?:s|ed|ing)?|cumpli[o\u00f3]|tiene|ten[i\u00ed]a)\s+))"
               r"\d{1,3}\b(?!\s*(?:minutes?|mins?|hours?|days?|weeks?|months?|%|percent|dollars|k\b|am\b|pm\b|:|"
               r"minutos|horas|d[i\u00ed]as|semanas|meses))"),
    re.compile(r"(?P<pre>)(?i:\b\d{1,3}\s+a\u00f1os(?:\s+de\s+edad)?)\b"),
)

_TITLE = r"(?:Mr|Mrs|Ms|Miss|Mx|Dr|Sr|Sra|Srta|Don|Do\u00f1a|Dona)\.?"
_CAP_WORD = r"[A-Z\u00C0-\u00DE][A-Za-z\u00C0-\u017F'\-]+"
_GREETING = re.compile(
    r"(?i:\b(hi|hey|hello|dear|hiya|morning|good morning|good afternoon|good evening|hola|"
    r"buenos d[i\u00ed]as|buenas tardes|buenas noches|estimad[oa]|querid[oa]))(\s+)"
    r"((?:" + _TITLE + r"\s+(?:(?:and|&|y)\s+" + _TITLE + r"\s+)?)?" + _CAP_WORD
    + r"(?:\s+" + _CAP_WORD + r")?)")
_NOT_NAMES = {"there", "all", "everyone", "everybody", "friends", "team", "folks", "guys", "again", "y'all",
              "yall", "neighbors", "neighbours", "family", "you", "everyone's", "amigos", "todos", "familia"}
_TITLED_NAME = re.compile(r"\b" + _TITLE + r"\s+(?:(?:and|&|y)\s+" + _TITLE + r"\s+)?" + _CAP_WORD)
_LI_MENTION = re.compile(r"@\[[^\]]{1,80}\]\([^)]*\)")
_HANDLE = re.compile(r"(?<![\w.@\[])@[A-Za-z0-9_.]{2,30}\b")
_RELATIONS = (r"clients?|clienta|cliente|customers?|applicants?|insured|wife|husband|son|daughter|mom|mother|dad|"
              r"father|sister|brother|grandson|granddaughter|grandma|grandpa|grandmother|grandfather|niece|nephew|"
              r"aunt|uncle|cousin|partner|fianc[e\u00e9]e?|boyfriend|girlfriend|friend|neighbou?r|coworker|boss|"
              r"esposa|esposo|hij[oa]|mam[a\u00e1]|pap[a\u00e1]|madre|padre|herman[oa]|abuel[oa]|ti[oa]|sobrin[oa]|"
              r"prim[oa]|vecin[oa]|amig[oa]")
_RELATION_NAME = re.compile(r"(?i:\b(?:" + _RELATIONS + r")),?(\s+)(" + _CAP_WORD + r"(?:\s+" + _CAP_WORD + r")?)")
_POSSESSIVE = re.compile(r"\b(" + _CAP_WORD + r")['\u2019]s\b")
_VOCATIVE = re.compile(r"(?m)^([ \t]*(?:[-*>]\s*|\d{1,2}[.)]\s*)?[\"'\u201c]?)(" + _CAP_WORD + r")(?=,)")

# Words a capitalized word before 's or a comma can be without being a name.
_NOT_NAME_WORDS = set("""
i i'm i've i'll i'd it that what here there let he she who where how when why everything nothing everyone everybody someone
somebody nobody anyone anybody today tonight tomorrow yesterday life mom dad god year mother father valentine
veteran veterans president labor women men children people america medicare medicaid linkedin facebook
instagram google gmail outlook apple amazon youtube tiktok one this the a an my your our their his her its
yes no okay ok so well also honestly thanks thank hi hey hello dear hola gracias please sorry congrats
congratulations friends folks everyone team neighbors neighbours family again first second third next then now
plus remember listen look quick good great sure oh hmm just real true best cheers warmly sincerely regards
morning afternoon evening night monday tuesday wednesday thursday friday saturday sunday january february march
april may june july august september october november december short warm plain friendly simple clear direct
gentle calm upbeat crisp casual formal kind honest brief long detailed fun light playful professional personal
positive cheerful relaxed easygoing steady patient open caring helpful practical straightforward funny chatty
balanced polite respectful bueno buena claro perfecto listo mira oye saludos amigos todos familia luego
finally usually sometimes often always never mostly lately later sooner meanwhile anyway besides instead
otherwise still yet however though although because since while if unless after before during until once
whether email text texts linkedin video voicemail scripts script post posts sign signoff sign-off greeting
note tip step reminder update example examples words phrases things voice tone story facts settings
ps p.s fyi btw heads yep yeah yup nope wow ah aw alright right perfect awesome cool exactly agreed understood
noted done correct fair fine nice lovely wonderful excellent amazing sweet welcome hiya howdy vale pues ojo si s\u00ed
usted ustedes t\u00fa tu vos christmas easter thanksgiving hanukkah kwanzaa navidad halloween juneteenth holidays
holiday faith greetings warm-hearted
""".split())

_HEALTH = re.compile(
    r"(?i:\b(?:diabetes|diabetic|pre-?diabetic|cancer de \w+|cancer|chemo(?:therapy)?|radiation treatment|heart attack|"
    r"heart failure|heart disease|stroke|copd|emphysema|dialysis|kidney disease|kidney failure|insulin|a1c|hiv|"
    r"hepatitis|alzheimer'?s|dementia|parkinson'?s|multiple sclerosis|bipolar|schizophrenia|"
    r"high blood pressure|blood pressure|hypertension|oxygen tank|biopsy|tumou?r|leukemia|lymphoma|sleep apnea|"
    r"opioids?|rehab|pregnant|pregnancy|miscarriage|transplant|bypass surgery|surgery|stent|"
    r"depression|depressed|anxiety|panic attacks?|ptsd|adhd|ocd|mental health|mental illness|asthma|"
    r"smok(?:e|es|ed|er|ers|ing)|tobacco|nicotine|vap(?:e|es|ing)|cigarettes?|bmi|obes(?:e|ity)|overweight|"
    r"arthritis|lupus|epilepsy|seizures?|cirrhosis|liver disease|cholesterol|thyroid|neuropathy|aneurysm|angina|"
    r"a-?fib|atrial fibrillation|arrhythmia|pacemaker|blood clots?|crohn'?s|colitis|autism|hospice|"
    r"hospitali[sz](?:ed|ation)|terminally ill|diagnos\w*|medications?|meds|prescriptions?|rx|cpap|"
    r"on oxygen|oxygen|autistic|autismo|autista|dialisis|oxigeno|"
    r"\d{2,3}\s?(?:lbs?|pounds|kg)|"
    r"metformin|lisinopril|atorvastatin|levothyroxine|amlodipine|metoprolol|omeprazole|simvastatin|losartan|"
    r"albuterol|gabapentin|hydrochlorothiazide|sertraline|montelukast|fluticasone|furosemide|pantoprazole|"
    r"escitalopram|prednisone|tramadol|bupropion|rosuvastatin|trazodone|citalopram|carvedilol|meloxicam|"
    r"clopidogrel|warfarin|apixaban|eliquis|rivaroxaban|xarelto|fluoxetine|duloxetine|glipizide|ozempic|"
    r"semaglutide|wegovy|mounjaro|tirzepatide|jardiance|januvia|lantus|humalog|trulicity|lexapro|zoloft|prozac|"
    r"xanax|alprazolam|lorazepam|clonazepam|oxycodone|hydrocodone|adderall|lipitor|synthroid|norvasc|plavix|"
    r"coumadin|cymbalta|wellbutrin|seroquel|quetiapine|lithium|methotrexate|humira|entresto|spiriva|symbicort|"
    r"advair|keytruda|tamoxifen|"
    r"depresion|ansiedad|asma|fuma|fumador(?:a|es)?|fumar|tabaco|presion alta|alta presion|hipertension|"
    r"colesterol|azucar alta|diabetic[oa]|quimio(?:terapia)?|infarto|ataque al corazon|derrame cerebral|embolia|"
    r"embarazada|embarazo|insulina|demencia|vih|diagnostic\w*|medicamentos?|medicinas?|recetas?|pastillas|"
    r"enfermedad(?:es)?|enferm[oa]|cirugia|rinon(?:es)?|renal)\b)")
_HEIGHT = re.compile(r"\b[4-7]\s?(?:'|\u2019|ft|feet|foot)\s?\d{1,2}(?:\s?(?:\"|\u201d|''|in(?:ches)?)\b|\"|\u201d)?")

# Common first names (English and Spanish) that aren't also everyday words, months or big
# places. A capitalized one is a name wherever it shows up.
_FIRST_NAMES = set("""
mary patricia jennifer linda elizabeth barbara susan jessica sarah karen lisa nancy betty sandra margaret ashley
kimberly emily donna michelle amanda melissa deborah stephanie dorothy rebecca sharon laura cynthia amy kathleen
angela shirley brenda emma anna pamela nicole samantha katherine christine helen debra rachel carolyn janet
maria catherine heather diane olivia julie joyce ruth lauren kelly christina joan evelyn judith andrea hannah
megan cheryl jacqueline martha teresa gloria sara janice ann anne kathryn abigail sophia frances alice judy
isabella julia denise danielle marilyn beverly natalie theresa diana brittany doris kayla alexis lori marie dana
tina wendy tammy rita peggy connie darlene gail lena elena carmen ana lucia sofia isabel guadalupe juana
veronica yolanda leticia adriana alejandra gabriela silvia claudia beatriz marisol mariana daniela valeria
fernanda ximena lupe rocio graciela norma irma elvira josefina pilar rosario dolores raquel monica sonia natalia
paula erica tracy stacy kristen courtney erin chelsea jasmine brianna shannon kim jill joanne kendra tanya
vanessa monique keisha latoya tamika aaliyah imani maya chloe zoe ella ava mia riley leah audrey claire stella
lucy nora hazel aria penelope layla scarlett camila naomi eva valentina gianna sadie piper lydia ariana priya
fatima aisha ama akua esi yvonne colleen maureen eileen bonnie loretta lorraine sylvia marcia arlene geraldine
james john robert michael william david richard joseph thomas charles christopher daniel matthew anthony donald
steven paul andrew joshua kenneth kevin brian george edward ronald timothy jason jeffrey ryan jacob gary nicholas
eric jonathan stephen larry justin scott brandon benjamin samuel gregory alexander patrick raymond dennis jerry
tyler aaron jose adam nathan henry douglas zachary peter kyle walter ethan jeremy harold keith roger noah gerald
carl terry sean arthur lawrence jesse dylan bryan joe jordan billy bruce albert willie gabriel logan alan juan
wayne roy ralph randy vincent russell elijah louis bobby philip johnny mike dave steve tom tony jim jimmy danny
chris matt nick ken ben sam dan tim greg jeff raj ravi arjun anil sunil wei mohammed muhammad ahmed ali omar
hassan kwame kofi yaw luis carlos jorge miguel pedro manuel francisco antonio alejandro ricardo fernando javier
rafael roberto eduardo sergio diego andres mario hector raul ramon alberto arturo enrique oscar rodrigo victor
armando ernesto guillermo gustavo ignacio jaime joaquin marco mateo santiago sebastian pablo emilio felipe hugo
ivan ruben tomas mohamed marcus darnell deshawn terrell malik jamal andre leon calvin curtis derek travis shawn
craig todd chad brett cody dustin corey derrick marvin glenn howard fred earl leroy clarence harry ernest
stanley leonard dale wesley herbert melvin phillip allen lewis norman lloyd clifford francis bernard frederick
karl kurt neil ian evan owen liam lucas oliver elias isaac caleb luke levi wyatt jayden aiden connor colton
cameron landon nolan miles leo theo adrian julian gavin bryce seth spencer trevor mitchell maria lee
""".split())


def fold(text: str) -> str:
    """Lower case with accents taken off, one character for one character, so
    a match in the folded text sits at the same place in the original."""
    out = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch.lower())
            continue
        base = unicodedata.normalize("NFD", ch)[0]
        out.append(base.lower() if len(base.lower()) == 1 else ch)
    return "".join(out)


def _sub_folded(pattern, text: str, repl: str, trace: Optional[List[str]] = None, kind: str = "health") -> str:
    """Run a pattern on the folded text and swap each match in the original."""
    folded = fold(text)
    if len(folded) != len(text):
        out = pattern.sub(repl, text)
        if out != text and trace is not None and kind not in trace:
            trace.append(kind)
        return out
    parts, last = [], 0
    for m in pattern.finditer(folded):
        if trace is not None and kind not in trace:
            trace.append(kind)
        parts.append(text[last:m.start()])
        parts.append(repl)
        last = m.end()
    if not parts:
        return text
    parts.append(text[last:])
    return "".join(parts)


def _domain(url: str) -> str:
    host = re.sub(r"^(?:https?://)?", "", url, flags=re.I).split("/")[0].split("?")[0].split("#")[0]
    host = host.split("@")[-1].split(":")[0].lower()
    return host[4:] if host.startswith("www.") else host


def own_domains_from_profile(profile: Dict[str, object]) -> List[str]:
    """The agent's own web domains: their website, and their email's domain
    unless it's a big mail service everybody shares."""
    shared = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "live.com",
              "msn.com", "me.com", "comcast.net", "proton.me", "protonmail.com"}
    out = []
    site = str(profile.get("website") or "").strip()
    if site:
        out.append(_domain(site))
    email = str(profile.get("email") or "").strip()
    if "@" in email:
        dom = email.rsplit("@", 1)[1].lower()
        if dom not in shared:
            out.append(dom)
    return [d for d in out if d]


def own_names_from_profile(profile: Dict[str, object]) -> List[str]:
    """The agent's own name and agency name, word by word, so the scrubber
    leaves them alone anywhere. `goes_by` is the name they sign with ("Mike")."""
    out: List[str] = []
    for key in ("name", "agency_name", "first_name", "last_name", "preferred_name", "goes_by"):
        for w in re.findall(r"[A-Za-z\u00c0-\u017f'\-]+", str(profile.get(key) or "")):
            if len(w) >= 2 and w not in out:
                out.append(w)
    return out


# Common short forms of a first name, so an agent whose profile says Michael
# can sign "Mike". Keys and values are lower case with accents taken off.
NICKNAMES = {
    "michael": ("mike", "mikey"), "william": ("will", "bill", "billy", "willie"),
    "robert": ("rob", "bob", "bobby", "robbie"), "elizabeth": ("liz", "beth", "lizzie", "betsy"),
    "jennifer": ("jen", "jenny"), "katherine": ("kate", "katie", "kathy"), "catherine": ("kate", "katie", "cathy"),
    "kathleen": ("kathy", "kate"), "christopher": ("chris",), "christine": ("chris", "tina"),
    "christina": ("chris", "tina"), "alexander": ("alex",), "alexandra": ("alex", "lexi"), "jonathan": ("jon",),
    "daniel": ("dan", "danny"), "patricia": ("pat", "patty", "trish"), "patrick": ("pat",),
    "samuel": ("sam", "sammy"), "samantha": ("sam", "sammy"), "margaret": ("maggie", "peg", "peggy", "meg"),
    "james": ("jim", "jimmy", "jamie"), "thomas": ("tom", "tommy"), "david": ("dave",), "steven": ("steve",),
    "stephen": ("steve",), "anthony": ("tony",), "richard": ("rick", "rich", "ricky"), "joseph": ("joe", "joey"),
    "kenneth": ("ken", "kenny"), "edward": ("ed", "eddie", "ted"), "timothy": ("tim",), "matthew": ("matt",),
    "nicholas": ("nick",), "benjamin": ("ben",), "gregory": ("greg",), "jeffrey": ("jeff",),
    "andrew": ("andy", "drew"), "susan": ("sue", "susie"), "deborah": ("deb", "debbie"),
    "rebecca": ("becky", "becca"), "victoria": ("vicky", "tori"), "barbara": ("barb",), "pamela": ("pam",),
    "kimberly": ("kim",), "cynthia": ("cindy",), "jacqueline": ("jackie",), "abigail": ("abby",),
    "gabriel": ("gabe",), "gabriela": ("gaby", "gabby"),
    "jose": ("pepe",), "francisco": ("paco", "pancho"), "guadalupe": ("lupe",), "jesus": ("chuy",),
    "ignacio": ("nacho",), "alejandro": ("alex",), "roberto": ("beto",), "alberto": ("beto",),
    "eduardo": ("lalo",), "enrique": ("kike",), "dolores": ("lola",), "rosario": ("charo",),
    "manuel": ("manny",), "antonio": ("tony",), "ricardo": ("ricky",), "concepcion": ("concha",),
}


def nickname_forms(first: str) -> List[str]:
    """The first name and its common short forms (and the long form, when the
    name given is a short one), capitalized: Michael -> Michael, Mike, Mikey."""
    first = str(first or "").strip()
    if not first:
        return []
    key = fold(first)
    forms = [first]
    found = list(NICKNAMES.get(key, ()))
    for full, shorts in NICKNAMES.items():
        if key in shorts:
            found.append(full)
    for f in found:
        f = f[:1].upper() + f[1:]
        if f not in forms:
            forms.append(f)
    return forms


def signoff_names_from_profile(profile: Dict[str, object]) -> List[str]:
    """Names the agent may sign with or introduce themselves by ("Talk soon,
    Mike", "it's Mike from ..."): goes_by, the first name and its short forms."""
    out: List[str] = []
    firsts = []
    for key in ("goes_by", "preferred_name", "first_name"):
        v = str(profile.get(key) or "").strip()
        if v:
            firsts.append(v.split()[0])
    full = str(profile.get("name") or "").strip()
    if full:
        firsts.append(full.split()[0])
    for f in firsts:
        for form in nickname_forms(f):
            if form not in out:
                out.append(form)
    return out


def _url_is_own(url: str, own: Sequence[str]) -> bool:
    host = _domain(url)
    for d in own:
        d = _domain(d)
        if d and (host == d or host.endswith("." + d)):
            return True
    return False


# Names on file that are also everyday words ("Park", "Will", "Call") count only as a full name, or in a
# greeting or a sign-off.
_COMMON_WORDS = set("""
will may mark bill grace hope joy faith dawn rose june april august summer frank jack guy art pat sue ray rich
chase hunter lane drew dean grant reed bob park young king brown white green black long short little hill wood
hall bell ward price cash love day gay west north south east field banks bishop pope church house mills fox
wolf bush stone hunt rice rivers waters page best hart small strong rich sharp gold silver light good friend
case penny sandy rusty misty early lucky christian angel paris florence georgia virginia carolina austin dallas
jackson lincoln madison victoria charlotte savannah phoenix cruz luz paz dulce alma amber ruby ivy lily daisy
iris pearl crystal holly robin carol jean gene don rob max miles
call term swift golden sterling story honor noble major baker cook cooper porter mason fisher carter potter
turner walker weaver butler chandler glass hardy knight lamb lord marsh moody newman savage stout street sweet
wise woods frost snow rain winter spring storm bloom brook brooks cross dale ford forest glen grove heath lake
moss rock shore wells bridges cotton fields hay meadows autumn blossom brandy candy charity cherry destiny eden
harmony heaven honey journey justice liberty melody mercy patience precious prudence raven river sage serenity
sky star sunny trinity willow worth ace chance cliff colt dash deacon earl ernest rocky royal rush sonny wade
banner usted happy merry jolly hale bliss free freeman goodman english french german irish welsh scott
law power powers rich gentry noble pierce price rhodes ross rowe saint sharp shepherd sloan stark steel steele
temple trent upton vance young bond booth bright buck burns bush chambers child coffey cole collier cotton
craft crane darling dean dove drake duke dunn fair fairchild fay ferry finch fitch fletcher flowers foster
garner gill goode gray grey hammer hand hanks hatch hawk hawkins hood horn hope hope house howard hurst ivey
jewel keen kidd kind kingdom knox lane lark law lewis lord love lovely lowe lucky mann march marsh mayo
merritt minor moon moore morrow nash noble nunn oakes parks patience paul payne peace pierce plum pool
pope pratt quick rains ransom rich ridge rivers roach root rose rowe sales salt sands shade sharp short
shy silk sims small snow sparks speed spring stamp starr steel stern stokes strange street strong summers
swan tate temple thorn tower trapp tucker vale vine wall walls ware warren waters webb west whitehead wild
wiley will winters wise wolfe wood woods wren wright yates
""".split())

# Words a capitalized word after "with", "for", "from" and the like can be without being a person:
# places, carriers, products, holidays, languages, services.
_SAFE_PROPER = set("""
alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois
indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri
montana nebraska nevada new hampshire jersey mexico york north south carolina dakota ohio oklahoma oregon
pennsylvania rhode island tennessee texas utah vermont virginia washington west wisconsin wyoming district
columbia puerto rico america usa us
philadelphia philly pittsburgh harrisburg allentown scranton erie lancaster reading chicago houston phoenix
antonio san diego dallas jose austin jacksonville fort worth columbus charlotte indianapolis francisco seattle
denver boston nashville detroit memphis portland vegas las louisville baltimore milwaukee albuquerque tucson
fresno sacramento atlanta miami orlando tampa raleigh omaha cleveland newark camden trenton wilmington
richmond norfolk buffalo albany brooklyn queens bronx manhattan staten jersey los angeles city county
mutual prudential transamerica aflac americo aetna humana cigna foresters gerber protective pacific nationwide
allianz athene corebridge aig metlife globe colonial penn northwestern massmutual guardian principal securian
sagicor ethos ladder haven fidelity assurity kemper equitable brighthouse ameritas symetra midland liberty
lincoln banner royal neighbors woodmen modern mutual of omaha american national united family life insurance
financial group benefits senior home health heritage security social care plus advantage supplement medigap
final expense term whole universal indexed iul annuity annuities ira roth hsa fia myga spia
navy army marines marine air force coast guard national veterans veteran vfw legion
english spanish espa\u00f1ol espanol ingl\u00e9s ingles french
christmas easter thanksgiving hanukkah kwanzaa navidad halloween juneteenth memorial independence labor
valentine valentine's mother's father's new year's
zoom teams calendly gmail outlook google facebook instagram linkedin tiktok youtube whatsapp text texts
medicare medicaid claude insured os
every each all more most business businesses seniors families kids parents grandparents retirees
teachers nurses firefighters police first responders owners members customers clients policyholders
details info information questions help free unsubscribe click reply start stop sign support service services
news update updates tips faq option options plan plans route stage part page section tab level legal general
mac macos linux windows ios android iphone ipad chrome safari edge firefox python terminal finder powershell git
homebrew docker excel word sheets docs drive dropbox icloud onedrive sharepoint
mon tue tues wed thu thur thurs fri sat sun jan feb mar apr jun jul aug sep sept oct nov dec
lunes martes mi\u00e9rcoles miercoles jueves viernes s\u00e1bado sabado domingo enero febrero marzo abril mayo junio
julio agosto septiembre octubre noviembre diciembre
""".split())


def names_regex(names: Iterable[str], keep: Iterable[str] = ()) -> Optional["re.Pattern"]:
    """One pattern for every name on file. Matching is case-sensitive: a name
    counts only with its capital letter ("Will Call", never "will call").
    Names that are also everyday words only match as part of a full name."""
    keep_l = {k.lower() for k in keep or []}
    singles, fulls = set(), set()
    for raw in names or []:
        raw = re.sub(r"\s+", " ", str(raw or "")).strip()
        words = [w for w in re.findall(r"[A-Za-z\u00c0-\u017f'\-]+", raw) if len(w) >= 2]
        if not words:
            continue
        if len(words) >= 2:
            fulls.add(" ".join(w[:1].upper() + w[1:] for w in words))
        for w in words:
            if w.lower() in keep_l or w.lower() in _COMMON_WORDS or w.lower() in _NOT_NAME_WORDS \
                    or fold(w) in _COMMON_WORDS:
                continue
            singles.add(w[:1].upper() + w[1:])
    alts = sorted(fulls, key=len, reverse=True) + sorted(singles, key=len, reverse=True)
    alts = [a for a in alts if a.lower() not in keep_l]
    if not alts:
        return None

    def word_pat(w: str) -> str:
        # The capital letter as written; the rest in any case (MCDONALD, McDonald).
        return re.escape(w[0]) + ("(?i:" + re.escape(w[1:]) + ")" if len(w) > 1 else "")

    body = "|".join(r"\s+".join(word_pat(w) for w in a.split(" ")) for a in alts)
    return re.compile(r"(?<![\w\[])(?:" + body + r")(?![\w\]])")


# What each placeholder is, in plain words, for the check's messages.
KIND_WORDS = {
    "ssn": "a Social Security number [ssn]", "email": "an email address [email]", "link": "a link [link]",
    "number": "an ID or policy-like number [number]", "address": "an address [address]",
    "phone": "a phone number [phone]", "amount": "a dollar amount [amount]", "date": "a date [date]",
    "age": "an age [age]", "health": "a health detail [health]",
    "greeting": "a name after a greeting [name]", "title": "a name after a title like Mrs. [name]",
    "mention": "an @mention [name]", "relation": "a name after a word like client or wife [name]",
    "possessive": "a name before 's [name]", "vocative": "a name opening a line [name]",
    "first": "a common first name [name]", "on_file": "a name on file [name]",
    "signoff": "a name in a sign-off or an introduction [name]",
    "after_word": "a name after a word like with, for, from or to [name]",
    "pair": "a name next to another name [name]", "family": "a family name [name]",
    "last": "a last name after a first name [name]",
}

_SIGNOFF_PHRASES = (r"thanks(?:\s+(?:again|so much|a lot|a bunch))?|thank you(?:\s+(?:again|so much))?|many thanks|"
                    r"talk soon|talk to you soon|speak soon|chat soon|see you soon|best|best regards|best wishes|"
                    r"all the best|kind regards|warm regards|regards|warmly|sincerely|cheers|take care|hugs|"
                    r"blessings|be well|stay well|with gratitude|gratefully|yours|"
                    r"gracias|muchas gracias|saludos|un abrazo|abrazos|atentamente|cordialmente|con cari\u00f1o|"
                    r"bendiciones|hasta pronto|nos vemos")
_POS_TAIL = r"(?=[,.!?;:\"\u201d')\]]|[ \t]*$)"
_SO_START = r"(?:^[ \t]*(?:[-*>][ \t]+)?|(?<=[.!?:;\"\u201c(\u2014])[ \t]*)"
_INTRO_WORDS = (r"it's|it\u2019s|it is|this is|i'm|i\u2019m|i am|my name is|me llamo|soy|habla|le saluda|"
                r"te saluda")
_INTRO_TAIL = (r"(?=[ \t]*(?:[,.!?;:\"\u201d')]|$|(?i:from|with|de|con|here|again|at|over|calling)\b))")
_AFTER_WORDS = (r"with|when|from|for|to|met|meeting|called|calling|emailed|texted|visited|helped|like|about|"
                r"con|para")
_FAMILY_WORDS = r"family|families|household|kids|twins|clan|crew|familia"


def _position_patterns(name_pat: str, own: bool = False) -> List["re.Pattern"]:
    """Sign-off and introduction spots where a name is the writer's or the
    reader's: "Talk soon, Mike", "Thanks Ngozi,", "... - Mike", "it's Mike
    from". With own=True (the agent's own short names only) also "Mike here"
    and a line holding just the name. Group 2 is the name."""
    pats = [
        re.compile(r"(?m)(" + _SO_START + r"(?i:" + _SIGNOFF_PHRASES + r")[,!.]?[ \t]+(?:[-\u2013\u2014][ \t]?)?)("
                   + name_pat + r")" + _POS_TAIL),
        re.compile(r"(?m)(" + (r"(?:^[ \t]*|(?<=[.!?\"\u201c'])[ \t]*)" if own else r"(?<=[.!?\"\u201c'])[ \t]*")
                   + r"[-\u2013\u2014][ \t]?)(" + name_pat + r")(?=[.!,]?(?:[\"\u201d')]|[ \t]*$))"),
        re.compile(r"(?m)(\b(?i:" + _INTRO_WORDS + r")[ \t]+)(" + name_pat + r")" + _INTRO_TAIL),
    ]
    if own:
        pats += [re.compile(r"(?m)(^|(?<=[\s\"\u201c(]))(" + name_pat + r")(?=[ \t]+here(?:[,.!?;:\u2014]|[ \t]*$))"),
                 re.compile(r"(?m)^([ \t]*)(" + name_pat + r")(?=[ \t]*[,.]?[ \t]*$)")]
    return pats


_POSITIONS = _position_patterns(_CAP_WORD + r"(?:[ \t]+" + _CAP_WORD + r")?")
_AFTER_WORD = re.compile(r"(\b(?i:" + _AFTER_WORDS + r")[ \t]+)(" + _CAP_WORD + r")(?:([ \t]+)(" + _CAP_WORD
                         + r"))?(?![\w'\u2019])")
_PAIR = re.compile(r"(?<![\w\[])(" + _CAP_WORD + r")([ \t]+(?:and|&|y)[ \t]+)(" + _CAP_WORD + r")(?![\w'\u2019])")
_PAIR_AFTER = re.compile(r"(\[name\],?[ \t]+(?:and|&|y|or|o)[ \t]+)(" + _CAP_WORD + r")(?![\w'\u2019])")
_PAIR_BEFORE = re.compile(r"(?<![\w\[])(" + _CAP_WORD + r")(?=[ \t]+(?:and|&|y|or|o)[ \t]+\[name\])")
_FAMILY = re.compile(r"(\b(?i:the|los|las|la familia)[ \t]+)(" + _CAP_WORD + r")(?=[ \t]+(?i:" + _FAMILY_WORDS
                     + r")\b)")
_HOLIDAY_DATE = re.compile(r"(?i)^(?:4th|fourth)\s+of\s+july$")
# Spoken filler opening a line or a sentence, before a comma ("Um, okay so", "Bueno, mira"): never a name.
_FILLERS = (r"U+m+|U+h+m*|E+r+m*|E+h+|H+m+|M+m+|Mhm+|A+h+|O+h+|So|Well|Okay|Ok|Like|Anyway|Right|Alright|"
            r"Bueno|Pues|Este|Oye|Ya")
_FILLER_START = re.compile(r"(?m)((?:^[ \t]*(?:[-*>][ \t]*|\d{1,2}[.)][ \t]*)?|(?<=[.!?\u2026])[ \t]+)[\"'\u201c(]?)("
                           + r"(?i:" + _FILLERS + r"))(?=,)")
_PROTECT = "\ue000"


def _sub(pattern, repl, text: str, trace: Optional[List[str]], kind: str) -> str:
    """pattern.sub that notes the kind of detail whenever a match changes."""
    def f(m):
        r = repl(m) if callable(repl) else repl
        if r != m.group(0) and trace is not None and kind not in trace:
            trace.append(kind)
        return r
    return pattern.sub(f, text)


def scrub(text: str, own_domains: Optional[Iterable[str]] = None, names: Optional[Iterable[str]] = None,
          keep: Optional[Iterable[str]] = None, names_re=None, signoff_ok: Optional[Iterable[str]] = None,
          trace: Optional[List[str]] = None) -> str:
    """Swap personal details for placeholders: [email], [phone], [number],
    [ssn], [amount], [address], [link], [date] (dates; the 4th of July stays),
    [age] (an age tied to a person), [name] and [health] (a condition, a
    medicine or a word like "medication"). Names: after a greeting, a title,
    "my client" or "his wife", before 's, at the start of a line before a
    comma, in a sign-off or an introduction ("Thanks Ngozi,", "it's Ngozi"),
    after "with", "for", "from", "to" and the like, next to another name,
    "the Adeyemi family", common first names, and every name in `names` (the
    people on file, matched with their capital letter). Words in `keep` (the
    agent's own name and agency) and links on the agent's own domains are left
    alone; names in `signoff_ok` (the agent's short forms, "Mike") are left
    alone in a sign-off or an introduction. `trace`, when given, collects the
    kinds of detail found (keys of KIND_WORDS). Never sends anything anywhere."""
    if not text:
        return text or ""
    own = [d for d in (own_domains or []) if d]
    keep_l = {k.lower() for k in (keep or []) if k}
    out = unicodedata.normalize("NFC", text)

    # The agent's own short name where they sign or introduce themselves stays as it is.
    held: List[str] = []
    ok_names = [n for n in (signoff_ok or []) if n and re.match(r"^[A-Za-z\u00c0-\u017f'\-]{2,}$", n)]
    if ok_names:
        ok_pat = "|".join(re.escape(n) for n in sorted(set(ok_names), key=len, reverse=True))
        ok_pat = r"(?<![\w\[])(?:" + ok_pat + r")(?![\w\]])"

        def _hold(m):
            held.append(m.group(2))
            return m.group(1) + _PROTECT + chr(0xE100 + len(held) - 1) + _PROTECT

        for pat in _position_patterns(ok_pat, own=True):
            out = pat.sub(_hold, out)

    def _hold_filler(m):
        held.append(m.group(2))
        return m.group(1) + _PROTECT + chr(0xE100 + len(held) - 1) + _PROTECT

    out = _FILLER_START.sub(_hold_filler, out)

    out = _sub(_SSN_LABELED, lambda m: m.group(0)[:m.start(1) - m.start(0)] + "[ssn]", out, trace, "ssn")
    out = _sub(_SSN, "[ssn]", out, trace, "ssn")
    out = _sub(_SSN_LAST4, lambda m: m.group(0)[:-4] + "[ssn]", out, trace, "ssn")
    out = _sub(_LI_MENTION, "[name]", out, trace, "mention")
    out = _sub(_EMAIL, "[email]", out, trace, "email")
    out = _sub(_EMAIL_SPELLED, "[email]", out, trace, "email")

    def _url(m):
        raw = m.group(0)
        trail = ""
        while raw and raw[-1] in ".,;:!?":
            trail = raw[-1] + trail
            raw = raw[:-1]
        return (raw if _url_is_own(raw, own) else "[link]") + trail

    out = _sub(_URL, _url, out, trace, "link")
    out = _sub(_MBI, "[number]", out, trace, "number")
    out = _sub(_LABELED_NUMBER, lambda m: m.group(0)[:m.start(1) - m.start(0)] + "[number]", out, trace, "number")
    out = _sub(_PO_BOX, "[address]", out, trace, "address")
    out = _sub(_ADDRESS, "[address]", out, trace, "address")
    out = _sub(_CITY_STATE_ZIP, "[address]", out, trace, "address")
    out = _sub(_PHONE, "[phone]", out, trace, "phone")
    out = _sub(_PHONE_INTL, "[phone]", out, trace, "phone")
    out = _sub(_AMOUNT, "[amount]", out, trace, "amount")
    for pat in _DATES:
        out = _sub(pat, lambda m: m.group(0) if _HOLIDAY_DATE.match(m.group(0)) else "[date]", out, trace, "date")
    for pat in _AGES:
        out = _sub(pat, lambda m: m.group("pre") + "[age]", out, trace, "age")
    out = _sub(_GROUPED_DIGITS, "[number]", out, trace, "number")
    out = _sub(_CODE, "[number]", out, trace, "number")
    out = _sub(_CODE_ANY_CASE, "[number]", out, trace, "number")
    out = _sub(_MIXED_CODE, "[number]", out, trace, "number")
    out = _sub(_LONG_DIGITS, "[number]", out, trace, "number")

    def _greet(m):
        words = m.group(3).split()
        if words and words[0].lower().strip(",.!") in _NOT_NAMES:
            return m.group(0)
        if words and words[0].strip(",.!").lower() in keep_l:
            return m.group(0)
        return m.group(1) + m.group(2) + "[name]"

    out = _sub(_GREETING, _greet, out, trace, "greeting")
    out = _sub(_TITLED_NAME, "[name]", out, trace, "title")
    out = _sub(_HANDLE, "[name]", out, trace, "mention")

    def _is_name(word: str) -> bool:
        w = word.lower().replace("\u2019", "'")
        return w not in keep_l and w not in _NOT_NAME_WORDS

    def _plain_name(word: str) -> bool:
        """A capitalized word in a spot where it's most likely a person: not
        the agent's own, not a place, carrier, product, holiday or service,
        and not an acronym."""
        w = word.lower().replace("\u2019", "'")
        if word.isupper() or w in keep_l or w in _NOT_NAME_WORDS or w in _SAFE_PROPER or fold(w) in _SAFE_PROPER:
            return False
        if "-" in w and any(part in _SAFE_PROPER or part in _NOT_NAME_WORDS for part in fold(w).split("-")):
            return False  # Spanish-speaking, Medicare-eligible
        return not w.endswith("ly")

    def _sentence_start(m) -> bool:
        before = m.string[max(0, m.start() - 200):m.start()].rstrip(" \t\"'\u201c(")
        before = re.sub(r"(?:^|\n)[ \t]*(?:[-*>]|\d{1,2}[.)])$", "\n", before)
        return not before or before[-1] in ".!?:\n"

    def _possessive(m):
        if _sentence_start(m) or not _is_name(m.group(1)):
            return m.group(0)
        return "[name]" + m.group(0)[len(m.group(1)):]

    def _relation(m):
        words = m.group(2).split()
        if not _is_name(words[0]):
            return m.group(0)
        return m.group(0)[:m.start(2) - m.start(0)] + "[name]"

    out = _sub(_RELATION_NAME, _relation, out, trace, "relation")
    out = _sub(_POSSESSIVE, _possessive, out, trace, "possessive")
    out = _sub(_VOCATIVE, lambda m: (m.group(1) + "[name]") if _is_name(m.group(2)) and not m.group(2).endswith("ly")
               else m.group(0), out, trace, "vocative")

    def _position(m):
        words = m.group(2).split()
        if not _plain_name(words[0]):
            return m.group(0)
        return m.group(1) + "[name]"

    for pat in _POSITIONS:
        out = _sub(pat, _position, out, trace, "signoff")

    def _first(m):
        word, suffix = m.group(0), ""
        if word[-2:] in ("'s", "\u2019s"):
            word, suffix = word[:-2], word[-2:]
        if fold(word) not in _FIRST_NAMES or word.lower() in keep_l:
            return m.group(0)
        return "[name]" + suffix

    out = _sub(re.compile(r"(?<![\w\[])" + _CAP_WORD + r"(?![\w\]])"), _first, out, trace, "first")
    pattern = names_re if names_re is not None else (names_regex(names, keep) if names else None)
    if pattern is not None:
        out = _sub(pattern, "[name]", out, trace, "on_file")

    def _after(m):
        if not _plain_name(m.group(2)):
            return m.group(0)
        tail = ""
        if m.group(4):
            tail = m.group(3) + ("[name]" if _plain_name(m.group(4)) else m.group(4))
        return m.group(1) + "[name]" + tail

    out = _sub(_AFTER_WORD, _after, out, trace, "after_word")
    out = _sub(_FAMILY, lambda m: m.group(1) + "[name]" if _plain_name(m.group(2)) else m.group(0), out, trace,
               "family")
    out = _sub(_PAIR, lambda m: ("[name]" + m.group(2) + "[name]")
               if _plain_name(m.group(1)) and _plain_name(m.group(3)) and not _sentence_start(m)
               else m.group(0), out, trace, "pair")
    for _ in range(3):  # "[name], Nguyen and Kowalski": each one next to a name already found
        before = out
        out = _sub(_PAIR_AFTER, lambda m: m.group(1) + "[name]" if _plain_name(m.group(2)) else m.group(0), out,
                   trace, "pair")
        out = _sub(_PAIR_BEFORE, lambda m: "[name]" if _plain_name(m.group(1)) else m.group(0), out, trace, "pair")
        if out == before:
            break
    # "[name] Garcia": the word after a first name is the last name.
    out = _sub(re.compile(r"\[name\][ \t]+(" + _CAP_WORD + r")(?![\w\]'\u2019])"),
               lambda m: "[name]" if _is_name(m.group(1)) and m.group(1).lower() not in _SAFE_PROPER else m.group(0),
               out, trace, "last")
    out = re.sub(r"\[name\](?:[ \t]+\[name\])+", "[name]", out)
    out = _sub(_HEIGHT, "[health]", out, trace, "health")
    out = _sub_folded(_HEALTH, out, "[health]", trace)
    if held:
        out = re.sub(_PROTECT + r"(.)" + _PROTECT, lambda m: held[ord(m.group(1)) - 0xE100], out)
    return out


def scrub_changes(text: str, own_domains: Optional[Iterable[str]] = None, names: Optional[Iterable[str]] = None,
                  keep: Optional[Iterable[str]] = None, signoff_ok: Optional[Iterable[str]] = None
                  ) -> List[Dict[str, str]]:
    """Each line the scrubber would change: its number, the kinds of detail
    (plain words, never the detail itself) and what the line would become."""
    changes = []
    pattern = names_regex(names, keep) if names else None
    for no, line in enumerate(text.splitlines(), 1):
        trace: List[str] = []
        after = scrub(line, own_domains, keep=keep, names_re=pattern, signoff_ok=signoff_ok, trace=trace)
        if after != unicodedata.normalize("NFC", line):
            kinds = [KIND_WORDS.get(k, k) for k in trace] or [KIND_WORDS["first"]]
            changes.append({"line": no, "kinds": "; ".join(kinds), "becomes": after.strip()})
    return changes


# ------------------------------------------------------------------ names on file

_NAME_LINE = re.compile(r"^\s*-?\s*(first_name|last_name|preferred_name|goes_by|name|full_name)\s*:\s*(.*)$")
_NAME_COLUMNS = ("first_name", "last_name", "preferred_name", "name", "full_name")
_NAME_FILLER = {"household", "households", "family", "familia", "the", "los", "las", "and", "y", "&", "of", "mr",
                "mrs", "ms", "dr", "sr", "sra", "jr", "ii", "iii"}


def _clean_value(raw: str) -> str:
    v = raw.strip()
    if v[:1] in ("\"", "'"):
        q = v[0]
        end = v.find(q, 1)
        v = v[1:end] if end > 0 else v[1:]
    else:
        v = v.split(" #", 1)[0]
    v = v.strip().strip("\"'")
    if v.lower() in ("null", "none", "~", "[]", "{}"):
        return ""
    return v


def _name_words(value: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z\u00c0-\u017f'\-]+", value or "") if w.lower().strip(".") not in _NAME_FILLER]
    return " ".join(words)


def agent_own_names(data_dir) -> Dict[str, object]:
    """The agent's own names from agent/profile.md: {"profile": dict,
    "keep": [words], "signoff": [short forms]}. A missing profile gives empty
    lists."""
    from .records import read_frontmatter  # local: keeps the import light
    profile: Dict[str, object] = {}
    p = Path(data_dir) / "agent" / "profile.md" if data_dir else None
    if p is not None and p.is_file():
        try:
            profile = read_frontmatter(p)
        except Exception:
            profile = {}
    return {"profile": profile, "keep": own_names_from_profile(profile),
            "signoff": signoff_names_from_profile(profile)}


def names_on_file(data_dir) -> List[str]:
    """Every person's name the data folder holds, as plain strings ("Adaeze
    Okonkwo", "Will Stone", "Okonkwo"): every person in a household file
    (first, last and preferred names), leads/*.csv, the local CRM (crm/*.csv:
    leads, people, households, recruits, agents), recruits and team (*.md and
    *.csv) and people/. The agent's own name is left out. A file that can't be
    read is skipped. The one reader the voice tool and the humanizer share."""
    from .records import read_csv  # local: keeps the import light
    if not data_dir:
        return []
    root = Path(data_dir)
    names: List[str] = []
    seen = set()

    def add(*parts):
        full = _name_words(" ".join(str(p or "").strip() for p in parts if str(p or "").strip()))
        if len(full) >= 2 and full.lower() not in seen:
            seen.add(full.lower())
            names.append(full)

    def from_markdown(f: Path, use_name: bool):
        try:
            text = read_text_file(f)
        except Exception:
            return
        person: Dict[str, str] = {}

        def flush():
            if person:
                add(person.get("first_name"), person.get("last_name"))
                person.clear()

        for line in text.splitlines():
            if line.strip().startswith("```"):
                flush()
                continue
            m = _NAME_LINE.match(line)
            if not m:
                continue
            key, value = m.group(1), _clean_value(m.group(2))
            if not value:
                continue
            if key in ("first_name", "last_name"):
                if key in person:
                    flush()
                person[key] = value
            elif key in ("preferred_name", "goes_by"):
                add(value)
            elif use_name:
                add(value)
        flush()

    def from_csv(f: Path):
        try:
            rows = read_csv(f)
        except Exception:
            return
        for row in rows:
            row = {str(k or "").strip().lower(): v for k, v in row.items()}
            add(row.get("first_name"), row.get("last_name"))
            for col in ("preferred_name", "name", "full_name"):
                add(row.get(col))

    clients = root / "clients"
    if clients.is_dir():
        for f in sorted(clients.rglob("*.md")):
            from_markdown(f, use_name=False)  # a household's name: is its title ("Okonkwo household")
    for folder in ("leads", "crm", "recruits", "team", "people"):
        d = root / folder
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.csv")):
            from_csv(f)
        if folder in ("recruits", "team", "people"):
            for f in sorted(d.glob("*.md")):
                from_markdown(f, use_name=True)

    own = agent_own_names(root)
    profile = own["profile"]
    own_full = {_name_words(str(profile.get(k) or "")).lower() for k in ("name", "preferred_name", "goes_by")}
    own_full.discard("")
    own_words = {w.lower() for w in own["keep"]} | {w.lower() for w in own["signoff"]}
    out = []
    for n in names:
        low = n.lower()
        if low in own_full:
            continue
        if " " not in n and low in own_words:
            continue
        out.append(n)
    return out



def read_text_file(path) -> str:
    """A text file as str: UTF-8 with or without a byte-order mark, else
    Windows-1252 (Notepad's old default)."""
    return decode_text(Path(path).read_bytes())


def decode_text(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    lines = []
    for line in data.splitlines(True):
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(line.decode("cp1252", errors="replace"))
    return "".join(lines)


# ------------------------------------------------------------------ emojis

_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x2300, 0x23FF), (0xFE00, 0xFE0F),
    (0x1F1E6, 0x1F1FF), (0x200D, 0x200D), (0x20E3, 0x20E3), (0x3030, 0x3030), (0x303D, 0x303D),
    (0x3297, 0x3299), (0x2700, 0x27BF), (0xE0020, 0xE007F),
)


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES)


def emoji_count(text: str) -> int:
    """How many emoji characters are in text (joiners and variation marks not counted)."""
    return sum(1 for ch in text or "" if _is_emoji(ch) and ord(ch) not in (0x200D, 0xFE0F, 0xFE0E, 0x20E3))


def has_emoji(text: str) -> bool:
    return any(_is_emoji(ch) for ch in text or "")


# ------------------------------------------------------------------ mojibake (Meta exports)


def fix_mojibake(text: str) -> str:
    """Facebook and Instagram exports write UTF-8 bytes as separate characters
    ("caf\\u00c3\\u00a9"). Undo that when it plainly happened."""
    if not text or not any(0x80 <= ord(c) <= 0xFF for c in text):
        return text
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


# ------------------------------------------------------------------ the voice file

VOICE_HEADINGS = ("How I sound", "Words and phrases I use", "Things I never say",
                  "Three example messages in my voice")
CHANNEL_HEADINGS = ("Email", "Text", "LinkedIn", "Facebook and Instagram", "Video and voicemail scripts")
FRONTMATTER_KEYS = ("name", "voice_version", "strength", "sources", "languages", "settings", "approved",
                    "updated", "edits_since_tune_up")
SETTING_VALUES = {
    "warmth": ("warm", "balanced", "crisp"),
    "length": ("short", "medium", "detailed"),
    "energy": ("calm", "upbeat"),
    "directness": ("direct", "gentle"),
    "humor": ("none", "light"),
    "story": ("facts-first", "story-first"),
}
STRENGTHS = ("starter", "good", "strong")
SOURCES = ("gmail", "outlook", "linkedin", "facebook", "instagram", "website", "bio", "texts", "voice-memo",
           "screenshots", "export", "picker", "samples", "best-practice")
STARTER_SOURCES = ("picker", "samples", "best-practice")
# Kinds of real source for "strong": email is one kind, social one, spoken one.
SOURCE_KINDS = {
    "gmail": "email", "outlook": "email",
    "linkedin": "social", "facebook": "social", "instagram": "social", "export": "social",
    "screenshots": "social",
    "voice-memo": "spoken",
    "website": "web", "bio": "web",
    "texts": "texts",
}
GOOD_WORDS = 300
STRONG_WORDS = 1500


def parse_frontmatter_lines(lines: Sequence[str]) -> Dict[str, object]:
    """The voice file's frontmatter: flat keys, plus one level of nested map
    (settings) and plain lists."""
    result: Dict[str, object] = {}
    key = None
    nested: List[str] = []

    def close():
        if key is None or not nested:
            return
        items = [n.strip() for n in nested if n.strip() and not n.strip().startswith("#")]
        if items and all(i.startswith("-") for i in items):
            result[key] = [parse_scalar(i[1:]) for i in items if i[1:].strip()]
        elif items:
            sub: Dict[str, object] = {}
            for i in items:
                m = re.match(r"^([A-Za-z_][\w\-]*)\s*:(.*)$", i)
                if m:
                    sub[m.group(1)] = parse_scalar(m.group(2)) if m.group(2).strip() else ""
            result[key] = sub

    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1] in (" ", "\t", "-") and key is not None:
            nested.append(line)
            continue
        m = re.match(r"^([A-Za-z_][\w\-]*)\s*:(.*)$", line)
        if not m:
            continue
        close()
        nested = []
        key = m.group(1)
        rest = m.group(2)
        val = parse_scalar(rest) if rest.strip() and not rest.strip().startswith("#") else ""
        result[key] = val
    close()
    return result


def _split_sections(body: str, marker: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    current = None
    buf: List[str] = []
    for line in body.splitlines():
        if line.startswith(marker) and not line.startswith(marker + "#"):
            if current is not None:
                out[current] = "\n".join(buf).strip()
            current = line[len(marker):].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        out[current] = "\n".join(buf).strip()
    return out


def parse_voice_text(text: str) -> Dict[str, object]:
    fm_lines, body = split_frontmatter(text)
    sections = _split_sections(body, "## ")
    channels = _split_sections(sections.get("By channel", ""), "### ")
    # A "## " section's text stops at the next "## ", so By channel keeps its ### parts.
    return {"frontmatter": parse_frontmatter_lines(fm_lines), "has_frontmatter": bool(fm_lines),
            "sections": sections, "channels": channels, "body": body}


def parse_voice_file(path) -> Dict[str, object]:
    """Read agent/brand-voice.md: {"frontmatter": dict, "sections": {heading:
    text}, "channels": {heading: text}, "body": str, "path": str}. A missing
    file comes back with empty parts and "exists": False."""
    p = Path(path)
    if not p.is_file():
        return {"frontmatter": {}, "has_frontmatter": False, "sections": {}, "channels": {}, "body": "",
                "path": str(p), "exists": False}
    data = parse_voice_text(read_text_file(p))
    data["path"] = str(p)
    data["exists"] = True
    return data


def never_say_items(parsed: Dict[str, object]) -> List[str]:
    """The voice's never-say list, one plain line per item (for the humanizer)."""
    text = parsed.get("sections", {}).get("Things I never say", "")
    items = []
    for line in str(text).splitlines():
        line = line.strip()
        if line.startswith(("-", "*")):
            item = line.lstrip("-* ").strip()
            if item:
                items.append(item)
    return items


def format_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(str(v) for v in value) + "]"
    if value is None or value == "":
        return '""'
    return str(value)


def set_frontmatter_values(text: str, values: Dict[str, object]) -> str:
    """Change top-level frontmatter keys line by line, keeping everything
    else exactly as it was. Missing keys go at the end of the frontmatter.
    A file with no frontmatter gets one."""
    lines = text.splitlines()
    trailing_nl = text.endswith("\n")
    if not lines or lines[0].strip() != "---":
        head = ["---", "name: brand-voice"] + ["%s: %s" % (k, format_value(v)) for k, v in values.items()] + ["---"]
        return "\n".join(head + lines) + ("\n" if trailing_nl or not lines else "")
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        raise ValueError("the frontmatter has no closing --- line")
    todo = dict(values)
    for i in range(1, end):
        m = re.match(r"^([A-Za-z_][\w\-]*)\s*:", lines[i])
        if m and m.group(1) in todo:
            key = m.group(1)
            lines[i] = "%s: %s" % (key, format_value(todo.pop(key)))
    extra = ["%s: %s" % (k, format_value(v)) for k, v in todo.items()]
    lines = lines[:end] + extra + lines[end:]
    return "\n".join(lines) + ("\n" if trailing_nl else "")


# ------------------------------------------------------------------ strength


def normalize_sources(sources: Iterable[str]) -> List[str]:
    out = []
    for s in sources or []:
        s = str(s).strip().lower().replace("_", "-").replace(" ", "-")
        if s == "voice-note" or s == "voicememo":
            s = "voice-memo"
        if s and s not in out:
            out.append(s)
    return out


def real_kinds(sources: Iterable[str]) -> List[str]:
    kinds = []
    for s in normalize_sources(sources):
        k = SOURCE_KINDS.get(s)
        if k and k not in kinds:
            kinds.append(k)
    return kinds


def strength_for(sources: Iterable[str], words: int) -> str:
    """starter: only best-practice, samples or picker (or too few words).
    good: a real source and about 300 words or more of the agent's writing.
    strong: two or more kinds of real source and about 1,500 words or more."""
    kinds = real_kinds(sources)
    words = int(words or 0)
    if len(kinds) >= 2 and words >= STRONG_WORDS:
        return "strong"
    if kinds and words >= GOOD_WORDS:
        return "good"
    return "starter"


def what_raises(sources: Iterable[str], words: int) -> str:
    """One plain line on what would make the voice stronger."""
    label = strength_for(sources, words)
    kinds = real_kinds(sources)
    if label == "strong":
        return "Your voice is strong. Your edits keep it sharp from here."
    if not kinds:
        return ("Connecting your email, or sharing a few of your posts or a 60-second voice memo, "
                "would make it good.")
    if label == "starter":
        return "A few more of your own emails or posts (about 300 words in all) would make it good."
    missing = [k for k in ("email", "social", "spoken") if k not in kinds]
    names = {"email": "connecting your email", "social": "a few of your posts",
             "spoken": "a 60-second voice memo"}
    add = names[missing[0]] if missing else "another kind of source"
    if words < STRONG_WORDS:
        return "More of your writing (about 1,500 words), plus %s, would make it strong." % add
    return "Adding %s would make it strong." % add


# ------------------------------------------------------------------ style numbers

_WORD = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*", re.UNICODE)
_CONTRACTION = re.compile(r"\b[^\W_]+(?:n['\u2019]t|['\u2019](?:re|ll|ve|d|m))\b", re.I | re.UNICODE)
_S_CONTRACTIONS = {"it's", "that's", "let's", "what's", "here's", "there's", "who's", "he's", "she's",
                   "where's", "how's", "everything's", "nothing's"}
_FIRST_PERSON = {"i", "me", "my", "mine", "myself", "i'm", "i've", "i'll", "i'd"}
_WE = {"we", "us", "our", "ours", "ourselves", "we're", "we've", "we'll", "we'd"}
_GREET_LINE = re.compile(r"^(?i:(hi|hey|hello|dear|hiya|good morning|good afternoon|good evening|morning|hola|"
                         r"buenos d[i\u00ed]as|buenas tardes|estimad[oa]|querid[oa]))\b")
_SIGNOFF_WORDS = ("thanks", "thank you", "best", "talk soon", "cheers", "take care", "regards", "warmly",
                  "sincerely", "all the best", "have a great", "gracias", "saludos", "un abrazo", "with gratitude",
                  "speak soon", "chat soon", "see you")
_QUOTE_START = re.compile(r"^(?:On .{4,200} wrote:|-{2,}\s*Original Message\s*-{2,}|From: .+|"
                          r"Sent from my \w+.*|_{5,})\s*$", re.I)


def strip_quoted(text: str) -> str:
    """Drop quoted replies (lines starting with >, and everything after
    "On ... wrote:" or an Original Message line)."""
    keep = []
    for line in (text or "").splitlines():
        if _QUOTE_START.match(line.strip()):
            break
        if line.lstrip().startswith(">"):
            continue
        keep.append(line)
    return "\n".join(keep).strip()


def strip_quoted_samples(text: str) -> str:
    """strip_quoted() on each sample (samples are separated by --- lines)."""
    parts = [strip_quoted(s) for s in split_samples(text)]
    return "\n---\n".join(p for p in parts if p.strip())


def split_samples(text: str) -> List[str]:
    """Samples are separated by a line holding only ---."""
    parts, buf = [], []
    for line in (text or "").splitlines():
        if line.strip() == "---":
            if "\n".join(buf).strip():
                parts.append("\n".join(buf).strip())
            buf = []
        else:
            buf.append(line)
    if "\n".join(buf).strip():
        parts.append("\n".join(buf).strip())
    return parts


def words_of(text: str) -> List[str]:
    return _WORD.findall(text or "")


def _sentences(text: str) -> List[str]:
    out = []
    for line in (text or "").splitlines():
        for s in re.split(r"(?<=[.!?])\s+", line.strip()):
            if words_of(s):
                out.append(s.strip())
    return out


def _syllables(word: str) -> int:
    w = word.lower()
    w = re.sub(r"[^a-z]", "", w)
    if not w:
        return 1
    groups = re.findall(r"[aeiouy]+", w)
    n = len(groups)
    if w.endswith("e") and n > 1 and not w.endswith(("le", "ee")):
        n -= 1
    return max(1, n)


def _greeting_of(sample: str) -> str:
    first = next((l.strip() for l in sample.splitlines() if l.strip()), "")
    m = _GREET_LINE.match(first)
    if not m:
        return ""
    rest = first[m.end():]
    cut = re.match(r"^[^,!.:\n]{0,30}[,!.:]?", rest)
    g = (m.group(0) + (cut.group(0) if cut else "")).strip()
    return g[:40]


def _signoff_of(sample: str) -> str:
    lines = [l.strip() for l in sample.splitlines() if l.strip()]
    if len(lines) < 2:
        return ""
    last = lines[-1]
    cands = []
    if len(words_of(last)) <= 3 and not last.endswith((".", "?", "!")):
        cands.append(lines[-2])
    cands.append(last)
    for c in cands:
        low = c.lower().rstrip(",.! ")
        if len(words_of(c)) <= 5 and (c.endswith(",") or any(low.startswith(w) for w in _SIGNOFF_WORDS)):
            return c[:40]
    return ""


RULE_FLAG_PATTERNS = {
    "guarantee": re.compile(r"(?i)\bguarantee(?:d|s)?\b(?![- ]issue)"),
    "risk_free": re.compile(r"(?i)\brisk[- ]free\b|\bno risk\b"),
    "income_claim": re.compile(r"(?i)\b(?:make|earn|made|earned)\s+\$?\d[\d,]*k?\b|\bsix figures?\b|\bsix-figure\b"),
    "investment_word": re.compile(r"(?i)\b(?:iul|indexed universal life)\b[^.!?\n]{0,60}\binvestment\b"),
    "urgency": re.compile(r"(?i)\b(?:act now|limited time|before it'?s too late|rates go up|don'?t wait)\b"),
}


def rule_flags(samples: Sequence[str]) -> Dict[str, int]:
    """How many samples hold something a new draft must never copy."""
    flags = {k: 0 for k in RULE_FLAG_PATTERNS}
    flags["emoji"] = 0
    for s in samples:
        for k, pat in RULE_FLAG_PATTERNS.items():
            if pat.search(s):
                flags[k] += 1
        if has_emoji(s):
            flags["emoji"] += 1
    return flags


def style_stats(samples: Sequence[str], keep: Iterable[str] = (), signoff_ok: Iterable[str] = ()
                ) -> Dict[str, object]:
    """Style numbers from the agent's own samples (already scrubbed). Greetings
    and sign-offs are scrubbed again on their own, so "Thanks Ngozi," comes
    back "Thanks [name],"; the agent's own name (`keep`, `signoff_ok`) stays."""
    samples = [strip_quoted(s) for s in samples]
    samples = [s for s in samples if words_of(s)]
    all_words: List[str] = []
    sentence_lengths: List[int] = []
    questions = exclaims = 0
    syllables = 0
    lines_total = short_lines = 0
    contractions = 0
    emojis = 0
    greetings: Counter = Counter()
    signoffs: Counter = Counter()
    per_sample: List[int] = []
    for s in samples:
        w = words_of(s)
        all_words.extend(w)
        per_sample.append(len(w))
        emojis += emoji_count(s)
        contractions += len(_CONTRACTION.findall(s))
        contractions += sum(1 for x in w if x.lower().replace("\u2019", "'") in _S_CONTRACTIONS)
        for sent in _sentences(s):
            n = len(words_of(sent))
            sentence_lengths.append(n)
            stripped = sent.rstrip(" )\"'")
            if stripped.endswith("?"):
                questions += 1
            if stripped.endswith("!"):
                exclaims += 1
        for line in s.splitlines():
            if words_of(line):
                lines_total += 1
                if len(words_of(line)) <= 5:
                    short_lines += 1
        # Scrubbed again on their own, so a greeting is a pattern ("Hi [name],"), never a client's name.
        g = scrub(_greeting_of(s), keep=keep, signoff_ok=signoff_ok)
        if g:
            greetings[g] += 1
        so = scrub(_signoff_of(s), keep=keep, signoff_ok=signoff_ok)
        if so:
            signoffs[so] += 1
    syllables = sum(_syllables(x) for x in all_words)
    nw = len(all_words)
    ns = len(sentence_lengths)
    avg_sent = (sum(sentence_lengths) / ns) if ns else 0.0
    spread = math.sqrt(sum((x - avg_sent) ** 2 for x in sentence_lengths) / ns) if ns else 0.0
    lower = [x.lower().replace("\u2019", "'") for x in all_words]
    first = sum(1 for x in lower if x in _FIRST_PERSON)
    we = sum(1 for x in lower if x in _WE)
    grade = (0.39 * (nw / ns) + 11.8 * (syllables / nw) - 15.59) if (nw and ns) else 0.0
    avg_sample = (nw / len(samples)) if samples else 0.0

    def per100(n):
        return round(100.0 * n / nw, 1) if nw else 0.0

    def share(n, d):
        return round(n / d, 2) if d else 0.0

    suggested = {}
    if samples:
        suggested["length"] = "short" if avg_sample < 60 else ("medium" if avg_sample <= 160 else "detailed")
        suggested["energy"] = "upbeat" if share(exclaims, ns) >= 0.15 else "calm"
    return {
        "samples": len(samples),
        "words": nw,
        "words_per_sample": round(avg_sample, 1),
        "sentences": ns,
        "avg_sentence_words": round(avg_sent, 1),
        "sentence_spread": round(spread, 1),
        "contractions_per_100_words": per100(contractions),
        "question_rate": share(questions, ns),
        "exclamation_rate": share(exclaims, ns),
        "emoji_count": emojis,
        "first_person_per_100_words": per100(first),
        "we_per_100_words": per100(we),
        "reading_grade": round(max(grade, 0.0), 1),
        "short_line_share": share(short_lines, lines_total),
        "greetings": [g for g, _ in greetings.most_common(3)],
        "signoffs": [g for g, _ in signoffs.most_common(3)],
        "rule_flags": rule_flags(samples),
        "suggested": suggested,
    }


# ------------------------------------------------------------------ edits


PHRASE_WORDS = 12
PHRASE_CHARS = 80


def _phrase(tokens: Sequence[str]) -> str:
    return " ".join(tokens[:PHRASE_WORDS]).strip()[:PHRASE_CHARS].strip()


def edit_summary(before: str, after: str) -> Dict[str, object]:
    """A short word-level summary of what the agent cut and added."""
    a = re.findall(r"\S+", before or "")
    b = re.findall(r"\S+", after or "")

    def key(tok):
        # Match words, not their case or punctuation, so "Your" and "your," count as the same word.
        return re.sub(r"[^\w\[\]']", "", tok.lower().replace("\u2019", "'"))

    cut: List[str] = []
    added: List[str] = []
    matcher = SequenceMatcher(None, [key(t) for t in a], [key(t) for t in b], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("delete", "replace") and i2 > i1:
            cut.append(_phrase(a[i1:i2]))
        if tag in ("insert", "replace") and j2 > j1:
            added.append(_phrase(b[j1:j2]))
    cut = [c for c in cut if c][:5]
    added = [c for c in added if c][:5]
    text = []
    if cut:
        text.append("cut: " + "; ".join('"%s"' % c for c in cut))
    if added:
        text.append("added: " + "; ".join('"%s"' % c for c in added))
    text.append("%d words to %d" % (len(a), len(b)))
    return {"cut": cut, "added": added, "words_before": len(a), "words_after": len(b),
            "text": ", ".join(text)}


_I_FORMS = {"i", "i'm", "i've", "i'll", "i'd"}
_DAYS_MONTHS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february",
                "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"}


def phrase_is_safe(phrase: str, keep: Iterable[str] = ()) -> bool:
    """False when a cut or added phrase still looks personal after scrubbing:
    a run of 4 or more digits, a capitalized word mid-sentence (likely a
    name), or a health word."""
    if re.search(r"\d{4,}", phrase):
        return False
    if _HEALTH.search(fold(phrase)):
        return False
    keep_l = {k.lower() for k in keep or []}
    toks = phrase.split()
    for i, tok in enumerate(toks):
        word = re.sub(r"^[^\w\[]+|[^\w\]']+$", "", tok)
        if i == 0 or not word or word.startswith("[") or not word[0].isupper():
            continue
        low = word.lower().replace("\u2019", "'")
        if low in _I_FORMS or low in _DAYS_MONTHS or low in keep_l:
            continue
        if re.search(r"[.!?:]['\")\u201d]*$", toks[i - 1]):
            continue  # a new sentence starts here
        return False
    return True


def safe_summary(summary: Dict[str, object], keep: Iterable[str] = ()) -> Dict[str, object]:
    """The edit summary as it may be stored: short phrases that don't look
    personal, the word counts, and a plain line. Never the drafts."""
    def clean(items):
        out = []
        for x in items or []:
            x = _phrase(str(x).split())
            if x and phrase_is_safe(x, keep) and x not in out:
                out.append(x)
        return out[:5]

    cut, added = clean(summary.get("cut")), clean(summary.get("added"))
    try:
        wb, wa = int(summary.get("words_before") or 0), int(summary.get("words_after") or 0)
    except (TypeError, ValueError):
        wb = wa = 0
    text = []
    if cut:
        text.append("cut: " + "; ".join('"%s"' % c for c in cut))
    if added:
        text.append("added: " + "; ".join('"%s"' % c for c in added))
    text.append("%d words to %d" % (wb, wa))
    return {"cut": cut, "added": added, "words_before": wb, "words_after": wa, "text": ", ".join(text)}


def _norm_phrase(p: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"^[^\w\[]+|[^\w\]]+$", "", p.lower())).strip()


def edit_patterns(edits: Sequence[Dict[str, object]]) -> List[str]:
    """Plain lines naming what keeps happening across logged edits."""
    if not edits:
        return []
    cut_count: Counter = Counter()
    add_count: Counter = Counter()
    shorter = 0
    for e in edits:
        summ = e.get("summary") or {}
        for c in set(_norm_phrase(x) for x in summ.get("cut", []) if _norm_phrase(x)):
            cut_count[c] += 1
        for c in set(_norm_phrase(x) for x in summ.get("added", []) if _norm_phrase(x)):
            add_count[c] += 1
        wb, wa = summ.get("words_before") or 0, summ.get("words_after") or 0
        if wb and wa < 0.85 * wb:
            shorter += 1
    out = []
    for phrase, n in cut_count.most_common(3):
        if n >= 2:
            out.append('cut "%s" (%d times)' % (phrase, n))
    for phrase, n in add_count.most_common(2):
        if n >= 2:
            out.append('added "%s" (%d times)' % (phrase, n))
    if shorter >= 2 and shorter * 2 >= len(edits):
        out.append("made it shorter (%d of %d edits)" % (shorter, len(edits)))
    return out
