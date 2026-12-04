"""Shared code for the humanizer check (scripts/cli/ios_humanize.py).

Finds what makes a draft read as machine-written, and checks that a rewrite
kept every locked part of the original word for word: numbers (in digits, and
spelled out before a unit), money, percentages, dates and weekdays, times,
phone numbers, emails, links, the opt-out line, disclaimers and disclosures
(the agent's own, from their data folder, and lines that look like one, even
when wrapped over two lines), license numbers, carrier names, people's names
(the greeting name, a name after Mr./Mrs./Sra. and names on file), the
signature block after the sign-off, and anything inside quote marks.

It also lists what a rewrite added or changed: a fact the original didn't
have (a new number, date, weekday, relative day like "tomorrow", amount,
phone or link), a claim or pressure word from its list ("guaranteed",
"investment", "you'll qualify", "act now"), a value that moved to another
label, option, person, period ("a month" to "a year") or day, a fact said
fewer times, and a "not" that went missing. It catches the usual cases, not
every possible one: the compliance check still runs last on the final words.

Standard library only, Python 3.9+. Reads nothing but the files and the data
folder it's given, and never writes.
The word lists live in ai_tells.json beside this file, shared with the
skill's reference page (skills/humanizer/references/ai-tells.md).
"""

from __future__ import annotations

import bisect
import json
import re
import statistics
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import voice as _voice

DATA_FILE = Path(__file__).resolve().parent / "ai_tells.json"

CHANNELS = ("email", "text", "linkedin", "social", "script", "letter")
LANGS = ("en", "es")

FLAG_KINDS = (
    "stock_word", "stock_phrase", "em_dash", "emoji", "exclaim", "rule_of_three",
    "heading_in_message", "hashtag_wall", "title_case_line", "flat_rhythm", "voice_avoid",
)

_DATA_CACHE: Optional[dict] = None


def load_data() -> dict:
    global _DATA_CACHE
    if _DATA_CACHE is None:
        _DATA_CACHE = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return _DATA_CACHE


# ---------------------------------------------------------------- text helpers

_APOSTROPHES = {"’": "'", "‘": "'", "ʼ": "'"}


_FOLD_CACHE: Dict[str, str] = {}


def fold(text: str) -> str:
    """Lowercase, straight apostrophes, accents off. Same length as the input,
    so a match position in the folded text is the same position in the original."""
    if len(text) > 2000:
        hit = _FOLD_CACHE.get(text)
        if hit is None:
            if len(_FOLD_CACHE) > 8:
                _FOLD_CACHE.clear()
            hit = _FOLD_CACHE[text] = _fold(text)
        return hit
    return _fold(text)


def _fold(text: str) -> str:
    out = []
    for ch in text:
        ch = _APOSTROPHES.get(ch, ch)
        base = unicodedata.normalize("NFD", ch)[0] if ord(ch) > 127 else ch
        low = base.lower()
        out.append(low if len(low) == 1 else base)
    return "".join(out)


def prepare(text: str) -> str:
    """NFC (so accents are one character each) and plain line endings."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def squash(text: str) -> str:
    """Runs of whitespace become one space, so a new line break doesn't count as a change."""
    return re.sub(r"\s+", " ", text).strip()


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _phrase_regex(phrase: str) -> str:
    parts = [re.escape(p) for p in phrase.split()]
    body = r"\s+".join(parts)
    start = r"\b" if phrase[:1].isalnum() else ""
    end = r"\b" if phrase[-1:].isalnum() else ""
    return start + body + end


# ---------------------------------------------------------------- language

_ES_WORDS = {"el", "la", "los", "las", "de", "que", "y", "en", "su", "usted", "por", "para", "con", "una",
             "es", "le", "del", "al", "muy", "gracias", "hola", "saludos", "seguro", "cita", "esta", "como"}
_EN_WORDS = {"the", "and", "you", "your", "to", "of", "is", "for", "with", "a", "it", "this", "that", "we",
             "i", "my", "on", "at", "be", "are", "thanks", "hi", "can", "will", "have", "about"}


def detect_lang(text: str) -> str:
    words = re.findall(r"[a-z]+", fold(text))
    es = sum(1 for w in words if w in _ES_WORDS)
    en = sum(1 for w in words if w in _EN_WORDS)
    if re.search(r"[¿¡ñ]", text):
        es += 2
    return "es" if es > en else "en"


# ---------------------------------------------------------------- locked parts

_MONTHS_EN = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
              r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_MONTHS_ES = r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)"
_WEEKDAYS = (r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
             r"lunes|martes|miercoles|jueves|viernes|sabado|domingo)")
# Short weekday forms ("Fri.", "Thurs,", "vie. 20"). Only with a dot, a comma or a
# date right after, so "Sat down", "Sun" or "mar" (the sea) aren't weekdays.
_WEEKDAY_ABBR = r"(?:mon|tues?|wed|thu(?:rs?)?|fri|sat|sun|lun|mar|mie|jue|vie|sab|dom)"
_WEEKDAY_ANY = r"(?:" + _WEEKDAYS + r"|" + _WEEKDAY_ABBR + r")"

# Whole sentences that must survive as they are. Each regex (run on folded
# text) finds a trigger; the sentence holding it is the locked item. A
# sentence wrapped over two or more lines counts as one sentence.
_OPT_OUT_TRIGGERS = [
    r"\b(?:reply|text|send|txt|respond[ae]?|responde|responda|envie|envia|escriba)\s+(?:with\s+|con\s+)?[\"'“]?"
    r"(?:stop\s*all|stopall|stop|unsubscribe)\b",
    r"\b(?:stop|stopall|end|quit|cancel|unsubscribe)\s+to\s+(?:opt\s*-?\s*out|unsubscribe|end|cancel|quit|stop)\b",
    r"\breply\b[^.!?\n]{0,40}?\bto\s+(?:stop|opt\s*-?\s*out|unsubscribe|end\s+(?:texts|messages))\b",
    r"\bto\s+stop\s+(?:all\s+)?(?:these|getting|receiving|texts|messages|emails)\b",
    r"\bstop\s+(?:getting|receiving)\s+(?:these\s+|my\s+|our\s+)?(?:texts|messages|emails)\b",
    r"\brather\s+not\s+(?:get|receive|hear)\b",
    r"\bunsubscribe\b", r"\bopt\s*-?\s*out\b", r"\bdarse\s+de\s+baja\b", r"\bcancelar\s+(?:la\s+)?suscripcion\b",
    r"\b(?:msg|message)\s*(?:&|and)\s*data\s+rates\b", r"\bdata\s+rates\s+may\s+apply\b",
    r"\bpueden\s+aplicar(?:se)?\s+tarifas\b", r"\bdejar\s+de\s+recibir\b", r"\bno\s+(?:desea|quiere)\s+recibir\b",
]
# Keywords that are also everyday words ("end", "quit", "alto") count only in
# capitals or in quote marks: "Text END to stop", "responda BAJA". Run on the
# text itself, not the folded copy.
_OPT_OUT_CASED = re.compile(
    r"\b(?i:reply|text|send|txt|respond|responde|responda|env[ií]e|env[ií]a|escriba)\s+(?i:with\s+|con\s+)?"
    r"(?:(?:END|QUIT|CANCEL|STOP|STOPALL|UNSUBSCRIBE|BAJA|ALTO|PARAR)\b|[\"'“‘](?i:end|quit|cancel|baja|alto|parar)[\"'”’])")
_DISCLAIMER_TRIGGERS = [
    # affiliation, solicitation and Medicare marketing lines
    r"\bnot\s+(?:affiliated|connected)\b", r"\bendorsed\s+by\b", r"\bsolicitation\b", r"\bsolicitud\s+de\s+seguro\b",
    r"\bno\s+(?:esta\s+)?afiliad[oa]\b", r"\bwe\s+do\s+not\s+offer\s+every\s+plan\b", r"\bfederal\s+medicare\s+program\b",
    r"\bfor\s+(?:more\s+)?information\s+on\s+all\s+(?:of\s+)?your\s+options\b",
    r"\bnot\s+a\s+government\s+(?:agency|program)\b",
    r"\b(?:insurance|securities|annuities|products?)\s+(?:are\s+|is\s+)?offered\s+through\b",
    # underwriting, availability, quotes and guarantees
    r"\bsubject\s+to\s+(?:underwriting|approval|carrier\s+approval|change|terms|eligibility|medical)\b",
    r"\bnot\s+(?:be\s+)?available\s+in\s+(?:all|every)\s+states?\b", r"\bnot\s+a\s+quote\b",
    r"\bnot\s+a\s+guarantee\b", r"\bnot\s+guaranteed\b", r"\bmay\s+vary\b", r"\brates\s+vary\b",
    r"\bclaims[-\s]paying\s+ability\b", r"\bguarantees\s+are\s+(?:based|backed|subject)\b",
    r"\bnot\s+a\s+deposit\b", r"\bnot\s+fdic\b", r"\bnot\s+insured\s+by\b", r"\bmay\s+lose\s+value\b",
    r"\bpast\s+performance\b", r"\b(?:hypothetical|illustrative)\b", r"\billustrations?\s+(?:are|is)\s+not\b",
    r"\bfor\s+(?:general\s+)?informational\s+purposes\b", r"\bfor\s+information\s+(?:purposes\s+)?only\b",
    # licensing
    r"\blicensed\s+(?:in|to\s+sell|insurance|agent|producer)\b", r"\bnpn\b", r"\blicen[cs]e\s*(?:#|no\.|number)",
    r"\blicen[cs]e\s*(?:no\.?|number|#|num\.?)?\s*:?\s*#?\s*(?=[a-z0-9-]*\d)[a-z0-9][a-z0-9-]{3,}\b",
    r"\blic\.\s*#?\s*(?=[a-z0-9-]*\d)[a-z0-9][a-z0-9-]{3,}\b",
    r"\blicencia\s*(?:no\.?|num\.?|#)?\s*:?\s*#?\s*(?=[a-z0-9-]*\d)[a-z0-9][a-z0-9-]{3,}\b",
    # tax and legal pointers
    r"\bnot\s+(?:intended\s+as\s+)?(?:tax|legal)\s+(?:or\s+legal\s+)?advice\b",
    r"\b(?:talk|speak)\s+(?:to|with)\s+(?:a|your)\s+(?:tax\s+professional|tax\s+advisor|attorney)\b",
    r"\bconsult\s+(?:a|your)\s+(?:tax\s+professional|tax\s+advisor|attorney)\b",
    r"\bconsulte\s+(?:a|con)\s+(?:un|su)\s+(?:profesional\s+de\s+impuestos|abogad[oa]|asesor\s+fiscal)\b",
    r"\bno\s+es\s+(?:asesoria|consejo)\s+(?:fiscal|legal|de\s+impuestos)\b",
    # Spanish versions
    r"\bsujet[oa]\s+a\s+(?:la\s+)?(?:aprobacion|suscripcion|evaluacion)\b",
    r"\bno\s+(?:esta\s+)?disponibles?\s+en\s+todos\s+los\s+estados\b",
    r"\b(?:con\s+licencia|licenciad[oa]|autorizad[oa])\s+(?:en|para)\b",
    r"\bno\s+es\s+una\s+cotizacion\b", r"\bno\s+es\s+una\s+garantia\b", r"\bno\s+(?:esta|estan)\s+garantizad[oa]s?\b",
    r"\bpueden?\s+variar\b", r"\b(?:solo\s+)?(?:con|para)\s+fines\s+informativos\b",
]
_ADDRESS_LINE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Z0-9][A-Za-z0-9.'-]*\s+){1,4}(?i:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|"
    r"way|ct|court|pl|place|pike|hwy|highway|pkwy|parkway)\b\.?"
    r"|\b(?i:suite|ste)\.?\s+\d+\b"
    r"|\b[A-Z][a-z]+(?:\s[A-Z][a-z]+)*,\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")

_QUOTE_RE = re.compile(r"\"([^\"\n]{1,300})\"|“([^”\n]{1,300})”|«([^»\n]{1,300})»")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_LINK_RE = re.compile(r"\bhttps?://[^\s<>\"]+|\bwww\.[^\s<>\"]+|\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|net|org|us|co|info|biz|insurance|io|gov)(?:/[^\s<>\"]*)?\b",
                      re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<![\w-])(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?![\w-])|(?<![\w-])\d{10}(?![\w-])")
_MONEY_RE = re.compile(r"(?:US)?\$\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|million|mil)\b)?|\b\d[\d,]*(?:\.\d+)?\s(?:dollars|dolares|dólares)\b",
                       re.IGNORECASE)
_PERCENT_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s?%|\b\d+(?:[.,]\d+)?\s(?:percent|por\s+ciento)\b", re.IGNORECASE)
_DATE_RES = [
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"),
    re.compile(r"\b" + _MONTHS_EN + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?\b", re.IGNORECASE),
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTHS_EN + r"\b\.?(?:,?\s+\d{4})?", re.IGNORECASE),
    re.compile(r"\b\d{1,2}\s+de\s+" + _MONTHS_ES + r"(?:\s+de(?:l)?\s+\d{4})?\b", re.IGNORECASE),
]
_WEEKDAY_RE = re.compile(r"\b" + _WEEKDAYS + r"\b")
_WEEKDAY_ABBR_RE = re.compile(
    r"\b(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun|MON|TUE|TUES|WED|THU|THUR|THURS|FRI|SAT|SUN)\b"
    r"(?=\.|,|\s+\d|\s+(?i:" + _MONTHS_EN + r")\b)"
    r"|\b(?i:lun|mar|mi[eé]|jue|vie|s[aá]b|dom)\b(?=\.|,|\s+\d)")
# Relative days ("tomorrow", "next week", "mañana"; a weekday is a date). Only used
# to spot one a rewrite added: they aren't locked parts of the original.
_RELATIVE_DAY_RE = re.compile(
    r"\b(?:today|tonight|tomorrow|this\s+(?:week(?:end)?|month|morning|afternoon|evening)|"
    r"next\s+(?:week(?:end)?|month))\b"
    r"|\b(?:hoy|pasado\s+manana|esta\s+noche|esta\s+semana|este\s+fin\s+de\s+semana|este\s+mes|"
    r"(?:la\s+)?(?:proxima|siguiente)\s+semana|la\s+semana\s+que\s+viene|el\s+(?:proximo|siguiente)\s+mes|"
    r"el\s+mes\s+que\s+viene)\b"
    r"|(?<!la )(?<!las )(?<!una )(?<!esta )(?<!cada )(?<!pasado )\bmanana\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?:\s?(?:[ap]\.?\s?m\.?))?(?![\w])|\b\d{1,2}\s?[ap]\.?\s?m\b\.?", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\w.,])\d[\d,]*(?:\.\d+)?(?:st|nd|rd|th)?(?![\w]|[.,]\d)")

# Spelled-out numbers count when a unit comes right after ("ten years", "five
# options", "veinte años"). "one" and "uno/una" are left out: they're usually
# just "a".
_NUMWORDS_EN = (r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[- ](?:one|two|three|four|five|six|"
                r"seven|eight|nine))?|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
                r"fifteen|sixteen|seventeen|eighteen|nineteen|a\s+hundred|hundred|a\s+thousand|thousand|a\s+dozen|dozen)")
_UNITS_EN = (r"(?:years?|months?|weeks?|days?|hours?|minutes?|seconds?|polic(?:y|ies)|options?|plans?|payments?|"
             r"times|percent|dollars|people|persons?|kids?|children|carriers?|quotes?)")
_NUMWORDS_ES = (r"(?:dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|trece|catorce|quince|dieciseis|"
                r"diecisiete|dieciocho|diecinueve|veinte|veinti[a-z]+|treinta|cuarenta|cincuenta|sesenta|setenta|"
                r"ochenta|noventa|cien|ciento|doscientos|quinientos|mil)")
_UNITS_ES = (r"(?:anos?|mes(?:es)?|semanas?|dias?|horas?|minutos?|polizas?|opciones?|planes?|pagos?|veces|"
             r"por\s+ciento|dolares|personas?|hijos?|companias?|cotizaciones?)")
_NUMWORD_RE = re.compile(r"\b(" + _NUMWORDS_EN + r")(?=[- ]" + _UNITS_EN + r"\b)|\b(" + _NUMWORDS_ES + r")(?=\s+"
                         + _UNITS_ES + r"\b)")

# A greeting name ("Hi Dana,", "Hola Sra. Herrera") and a name after a title.
_CAP = r"[A-ZÁÉÍÓÚÑÜ][\wÁÉÍÓÚÑÜáéíóúñü'’-]+"
_TITLE = r"(?:Mr|Mrs|Ms|Miss|Mx|Dr|Sr|Sra|Srta|Don|Doña|Dña)"
_TITLE_NAME_RE = re.compile(r"(?<![\w])" + _TITLE + r"\.?\s+" + _CAP + r"(?:\s+" + _CAP + r")?")
_GREETING_RE = re.compile(
    r"^[ \t]*(?i:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|hola|estimad[oa]s?|querid[oa]s?|"
    r"buen[oa]s\s+(?:dias|días|tardes|noches))[ \t,]+(?:" + _TITLE + r"\.?\s+)?(" + _CAP + r"(?:[ \t]+" + _CAP + r")?)",
    re.MULTILINE)
# Greeting words that aren't a person's name ("Dear Valued Client", "Hi All", "Good morning Team").
_GREETING_NOT_NAMES = {
    "valued", "client", "clients", "customer", "customers", "member", "members", "policyholder", "policyholders",
    "friend", "friends", "neighbor", "neighbors", "neighbour", "neighbours", "team", "all", "everyone", "everybody",
    "there", "folks", "sir", "madam", "sirs", "family", "families", "parents", "homeowner", "homeowners",
    "guys", "y'all", "yall", "again", "you", "colleagues", "partners", "agents", "applicant", "insured",
    "cliente", "clientes", "estimado", "estimada", "amigo", "amiga", "amigos", "amigas", "todos", "todas",
    "familia", "vecinos", "equipo", "socios",
} | set(getattr(_voice, "_NOT_NAMES", ()))
_SIGN_OFF_LINE = re.compile(
    r"^(?:thanks|thank you|many thanks|thanks again|best|best regards|all the best|all best|regards|warm regards|"
    r"warmly|kind regards|sincerely|cheers|talk soon|take care|with thanks|respectfully|yours truly|"
    r"saludos|un saludo|saludos cordiales|atentamente|cordialmente|gracias|muchas gracias|con carino|abrazos)"
    r"\s*[,.]?$")

_ABBREV_END = re.compile(r"(?<![a-z0-9])(?:lic|no|num|ste|st|dr|mr|mrs|ms|sr|sra|srta|inc|llc|u\.s|e\.g|i\.e|vs)$")


def _is_abbrev(text: str, dot: int) -> bool:
    """True when the dot at `dot` ends a short form like "Lic." or "No.", not a sentence."""
    return _ABBREV_END.search(fold(text[max(0, dot - 10):dot])) is not None


_CAP_SPAN = 2000  # how far a sentence may reach from its trigger, so a huge paste stays fast


def _starts_block(line: str) -> bool:
    """A line that starts something new: a bullet, a heading, a greeting or a sign-off."""
    s = line.strip()
    return (not s or re.match(r"^(?:[-*+>#]|\d+[.)]\s)", s) is not None or _GREETING_RE.match(line) is not None
            or _SIGN_OFF_LINE.match(fold(s)) is not None or fold(s).startswith(("subject:", "asunto:")))


def _soft_wrapped(prev_line: str, next_line: str) -> bool:
    """True when next_line carries on the sentence prev_line started (a soft line break)."""
    p = prev_line.strip()
    if len(p.split()) < 5 or re.search(r"[.!?:;,]$", p) or _starts_block(prev_line) or _starts_block(next_line):
        return False  # a short line with no full stop is a line of its own (a name, a title, a license line)
    return True


def _units(text: str) -> Tuple[List[int], List[int]]:
    """Starts and ends of each run of lines joined across soft line breaks, in order."""
    starts: List[int] = []
    ends: List[int] = []
    pos = 0
    prev = None
    for line in text.split("\n"):
        if prev is not None and _soft_wrapped(prev, line):
            ends[-1] = pos + len(line)
        else:
            starts.append(pos)
            ends.append(pos + len(line))
        prev = line
        pos += len(line) + 1
    return starts, ends


def _word_edge(text: str, pos: int, forward: bool) -> int:
    """Move pos off the middle of a word (used where a very long sentence is cut short)."""
    if forward:
        while 0 < pos < len(text) and not text[pos - 1].isspace():
            pos += 1
    else:
        while 0 < pos < len(text) and not text[pos].isspace():
            pos -= 1
    return pos


def _sentence_bounds(text: str, pos: int, units: Optional[Tuple[List[int], List[int]]] = None) -> Tuple[int, int]:
    """The sentence holding pos. It can run over a soft line break, never past a blank line."""
    starts, ends = units if units is not None else _units(text)
    i = max(0, bisect.bisect_right(starts, pos) - 1)
    ustart, uend = starts[i], ends[i]
    lo = max(ustart, pos - _CAP_SPAN)
    hi = min(uend, pos + _CAP_SPAN)
    if lo > ustart:
        lo = _word_edge(text, lo, True)
    if hi < uend:
        hi = _word_edge(text, hi, False)
    start = lo
    for m in re.finditer(r"[.!?]+\s+", text[lo:pos]):
        if not _is_abbrev(text, lo + m.start()):
            start = lo + m.end()
    end = hi
    for m in re.finditer(r"[.!?]+(?=\s|$)", text[pos:hi]):
        if not _is_abbrev(text, pos + m.start()):
            end = pos + m.end()
            break
    return start, end


class _Taken:
    """Spans already locked, kept sorted so each overlap test is a quick lookup."""

    def __init__(self) -> None:
        self.starts: List[int] = []
        self.ends: List[int] = []

    def overlaps(self, start: int, end: int) -> bool:
        i = bisect.bisect_left(self.starts, end)  # spans starting before `end`
        return i > 0 and self.ends[i - 1] > start

    def add(self, start: int, end: int) -> None:
        i = bisect.bisect_left(self.starts, start)
        self.starts.insert(i, start)
        self.ends.insert(i, end)


_QUOTE_CHARS = "\"“”«»„"


def _phrase_span_regex(phrase: str) -> Optional[str]:
    """A folded, whitespace-flexible regex for a known disclaimer or name.

    The phrase's final punctuation is left off ("...quality purposes" with no
    full stop still matches), and any quote style matches any other."""
    words = fold(squash(phrase).lstrip(_QUOTE_CHARS).rstrip(".!?;:" + _QUOTE_CHARS + "'").strip()).split()
    if not words:
        return None

    def esc(word: str) -> str:
        out = []
        for ch in word:
            if ch in _QUOTE_CHARS:
                out.append("[" + re.escape(_QUOTE_CHARS) + "]")
            elif ch == "'":
                out.append("['‘’]")
            else:
                out.append(re.escape(ch))
        return "".join(out)

    rx = r"\s+".join(esc(w) for w in words)
    if words[0][:1].isalnum():
        rx = r"(?<![\w])" + rx
    if words[-1][-1:].isalnum():
        rx += r"(?![\w])"
    return rx


def _split_sentences(text: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9¿¡\"“(])", squash(text))
    return [p.strip() for p in parts if len(p.split()) >= 3]


# Names on file that are also everyday words ("Will", "Hope", "Best", "Call",
# "Term") are locked only as a full name ("Will Best") or in a greeting
# ("Hi Will,"), never on their own.
_EVERYDAY_NAMES = set("""
will hope may best call grant faith joy mark bill rose june april dawn sunny chase grace glory honor justice
summer autumn winter spring storm rain sky river brook ocean sage pepper ginger candy cherry apple berry
term price young king swift golden sterling love day cash banks rich bright noble major sharp strong
wise free hardy hale gay good goodman best fair early late lucky trust bond money penny nickel pound
sterling dollar worth may june april august march will want need hope wish joy mercy patience prudence
""".split()) | set(getattr(_voice, "_NOT_NAME_WORDS", ())) | (set(getattr(_voice, "_COMMON_WORDS", ())) - set("""
carol jean gene don rob max miles ruby amber ivy lily daisy iris pearl crystal holly robin austin dallas jackson
lincoln madison victoria charlotte savannah georgia virginia carolina florence paris christian angel cruz luz paz
dulce alma sandy rusty misty sue ray pat jack frank guy art bob drew dean reed lane hunter penny
""".split()))
_KNOWN_FIRST_NAMES = set(getattr(_voice, "_FIRST_NAMES", ())) - _EVERYDAY_NAMES


def _greeting_word_only(captured: str) -> bool:
    """True when a greeting's capitalized word isn't a name ("Valued Client", "All", "Team")."""
    first = fold(captured.split()[0]) if captured.split() else ""
    return first in _GREETING_NOT_NAMES


def _name_patterns(names: Optional[List[str]]) -> List[Tuple[str, bool]]:
    """(name, is_single_word) for each name worth looking for, longest first.

    Full names ("Will Best") are always kept. A single name that's also an
    everyday word ("Will", "Hope", "Best") is dropped."""
    out: Dict[str, bool] = {}
    for raw in names or []:
        n = squash(raw)
        if len(n) < 2:
            continue
        words = n.split()
        if len(words) >= 2:
            out[n] = False
            continue
        if not n[:1].isupper() or fold(n) in _EVERYDAY_NAMES or re.fullmatch(_WEEKDAY_ANY, fold(n)) \
                or re.fullmatch(_MONTHS_EN + r"|" + _MONTHS_ES, fold(n)):
            continue
        out.setdefault(n, True)
    return sorted(out.items(), key=lambda kv: len(kv[0]), reverse=True)


def _sentence_start(text: str, pos: int) -> bool:
    """True when pos is the first word of a sentence or a line."""
    i = pos - 1
    while i >= 0 and text[i] in " \t\"'“‘(*->":
        i -= 1
    return i < 0 or text[i] in ".!?:\n¿¡"


def _single_name_counts(text: str, start: int, end: int, name: str) -> bool:
    """A one-word name on file counts as a name unless it opens a sentence and
    nothing marks it as one: a comma, 's, or a second capitalized word after it.
    Common first names ("Dana", "Mike") always count."""
    if fold(name) in _KNOWN_FIRST_NAMES or not _sentence_start(text, start):
        return True
    after = text[end:end + 40]
    return re.match(r"\s*,|['’]s\b|\s+[A-ZÁÉÍÓÚÑÜ][a-záéíóúñü]", after) is not None


def find_locked(text: str, disclaimers: Optional[List[str]] = None, names: Optional[List[str]] = None,
                atomic_only: bool = False) -> List[dict]:
    """Every locked part of text, longest kinds first, with their spans.

    Returns [{"kind", "text", "start", "end"}]. A smaller item inside a bigger
    locked one (a number inside a disclaimer line) isn't listed again. The
    footer (every line after a sign-off like "Thanks,") is listed on top, as
    one item, without hiding the items inside it.

    disclaimers: the agent's own disclaimer lines (from agent/disclaimers.md and
    rules/compliance-profile.md); each one found in the text is locked whole, and
    so is each of its sentences. names: people's names on file; each one found
    (capitalized as written) is locked.

    atomic_only: only the small facts (numbers, money, percentages, dates and
    weekdays, times, phones, emails, links, carriers, number words, names), with
    no sentence-sized items. Used to spot facts a rewrite added.
    """
    text = prepare(text)
    folded = fold(text)
    items: List[dict] = []
    taken = _Taken()

    def add(kind: str, start: int, end: int, value: Optional[str] = None) -> None:
        while end > start and text[end - 1] in " \t\n.,;:!?)":
            end -= 1
        while start < end and text[start] in " \t\n(":
            start += 1
        if end <= start or taken.overlaps(start, end):
            return
        taken.add(start, end)
        items.append({"kind": kind, "text": value if value is not None else text[start:end],
                      "start": start, "end": end})

    units = _units(text) if not atomic_only else None
    if not atomic_only:
        for m in _QUOTE_RE.finditer(text):
            inner = next(g for g in m.groups() if g is not None)
            if len(inner.split()) >= 1:
                # The words inside the marks are locked; the marks themselves may change style.
                istart = m.start() + 1
                add("quote", istart, istart + len(inner), inner)
        known: List[str] = []
        for d in disclaimers or []:
            known.append(d)
            known.extend(_split_sentences(d))
        for phrase in sorted({squash(k) for k in known if len(squash(k).split()) >= 2}, key=len, reverse=True):
            rx = _phrase_span_regex(phrase)
            if rx:
                for m in re.finditer(rx, folded):
                    add("disclaimer", m.start(), m.end())
        for m in _ADDRESS_LINE.finditer(text):
            add("address", m.start(), m.end())
        for m in _OPT_OUT_CASED.finditer(text):
            if not taken.overlaps(m.start(), m.end()):
                s, e = _sentence_bounds(text, m.start(), units)
                add("opt_out", s, e)
        for kind, triggers in (("opt_out", _OPT_OUT_TRIGGERS), ("disclaimer", _DISCLAIMER_TRIGGERS)):
            for trig in triggers:
                for m in re.finditer(trig, folded):
                    if taken.overlaps(m.start(), m.end()):
                        continue
                    s, e = _sentence_bounds(text, m.start(), units)
                    add(kind, s, e)
    for m in _EMAIL_RE.finditer(text):
        add("email", m.start(), m.end())
    for m in _LINK_RE.finditer(text):
        add("link", m.start(), m.end())
    for m in _PHONE_RE.finditer(text):
        add("phone", m.start(), m.end())
    for m in _MONEY_RE.finditer(text):
        add("money", m.start(), m.end())
    for m in _PERCENT_RE.finditer(text):
        add("percent", m.start(), m.end())
    for rx in _DATE_RES:
        for m in rx.finditer(text):
            add("date", m.start(), m.end())
    if atomic_only:
        for m in _RELATIVE_DAY_RE.finditer(folded):
            add("relative_day", m.start(), m.end())
    for m in _WEEKDAY_RE.finditer(folded):
        add("date", m.start(), m.end())
    for m in _WEEKDAY_ABBR_RE.finditer(text):
        add("date", m.start(), m.end())
    for m in _TIME_RE.finditer(text):
        add("time", m.start(), m.end())
    for carrier in load_data().get("carriers", []):
        for m in re.finditer(_phrase_regex(carrier), text):
            add("carrier", m.start(), m.end())
    for m in _TITLE_NAME_RE.finditer(text):
        add("name", m.start(), m.end())
    not_names = []  # "Valued Client" in "Dear Valued Client,": never a name, even one on file
    for m in _GREETING_RE.finditer(text):
        if _greeting_word_only(m.group(1)):
            not_names.append((m.start(1), m.end(1)))
        else:
            add("name", m.start(1), m.end(1))
    for name, single in _name_patterns(names):
        for m in re.finditer(r"(?<![\w])" + r"\s+".join(re.escape(w) for w in name.split()) + r"(?![\w])", text):
            if single and not _single_name_counts(text, m.start(), m.end(), name):
                continue
            if any(a <= m.start() and m.end() <= b for a, b in not_names):
                continue
            add("name", m.start(), m.end())
    for m in _NUMWORD_RE.finditer(folded):
        add("number", m.start(), m.end())
    for m in _NUMBER_RE.finditer(text):
        add("number", m.start(), m.end())
    if not atomic_only:
        foot = _footer_span(text)
        if foot:
            items.append({"kind": "footer", "text": text[foot[0]:foot[1]], "start": foot[0], "end": foot[1]})
    items.sort(key=lambda i: i["start"])
    return items


_FOOTER_MAX_LINES = 12


def _footer_span(text: str) -> Optional[Tuple[int, int]]:
    """Everything after the last sign-off line ("Thanks,", "Saludos,"): the signature and footer."""
    lines = text.split("\n")
    pos = 0
    after = None
    for line in lines:
        pos += len(line) + 1
        if _SIGN_OFF_LINE.match(fold(line.strip())):
            after = pos
    if after is None or after >= len(text):
        return None
    rest = text[after:]
    stripped = rest.strip()
    if not stripped or len([l for l in stripped.split("\n") if l.strip()]) > _FOOTER_MAX_LINES:
        return None  # a "Thanks," high up in a long message isn't a sign-off
    start = after + (len(rest) - len(rest.lstrip()))
    return start, start + len(stripped)


def _key(kind: str, value: str) -> Tuple[str, str]:
    """How two locked items are compared: exactly, except a weekday's capital letter."""
    value = squash(prepare(value)).replace("’", "'")
    if kind == "date" and re.fullmatch(_WEEKDAY_ANY, fold(value)):
        return ("weekday", value.lower())
    if kind == "relative_day":
        return (kind, value.lower())
    return (kind, value)


def _normal(text: str) -> str:
    return squash(prepare(text)).replace("’", "'")


def _present(item_text: str, candidate: str, kind: str, _have: Optional[Tuple[str, str]] = None) -> bool:
    want = _normal(item_text)
    have, have_lower = _have if _have is not None else (_normal(candidate), _normal(candidate).lower())
    if kind == "date" and re.fullmatch(_WEEKDAY_ANY, fold(want)):
        # A weekday at the start of a sentence may pick up or lose a capital, but
        # never its accent: "miércoles" isn't "miercoles".
        return re.search(r"(?<![\w])" + re.escape(want.lower()) + r"(?![\w])", have_lower) is not None
    pre = r"(?<![0-9A-Za-z])" if want[:1].isalnum() else ""
    post = r"(?![0-9A-Za-z]|[.,]\d)" if want[-1:].isalnum() else ""
    return re.search(pre + re.escape(want) + post, have) is not None


def compare_locked(original: str, candidate: str, disclaimers: Optional[List[str]] = None,
                   names: Optional[List[str]] = None) -> List[dict]:
    """Each locked item of the original, once, with whether the candidate still has it exactly."""
    have = _normal(candidate)
    pair = (have, have.lower())
    seen = set()
    out = []
    for item in find_locked(original, disclaimers=disclaimers, names=names):
        key = (item["kind"], squash(item["text"]))
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": item["kind"], "text": squash(item["text"]),
                    "kept": _present(item["text"], candidate, item["kind"], pair)})
    return out


# ---------------------------------------------------------------- what a rewrite added or changed

# Negation words. "isn't" and "is not" count once each, so a contraction or
# its expansion is the same count. Run on folded text (no accents: "jamás"
# is "jamas", "ningún" is "ningun").
_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|nor|none|nothing|nobody|neither|without|cannot|nunca|ni|sin|jamas|tampoco|nada|nadie|"
    r"ningun[oa]?s?|dont|doesnt|didnt|cant|wont|isnt|arent|wasnt|werent|havent|hasnt|hadnt|wouldnt|shouldnt|"
    r"couldnt|aint)\b|n't\b")
# Set phrases with a "no" or "not" in them that don't turn a fact around, so
# a rewrite may drop them: "don't hesitate", "no rush", "it's not just X, it's Y".
_NEGATION_IDIOMS = re.compile(
    r"\b(?:don't|dont|do\s+not|no)\s+(?:hesitate|dude|dudes|pressure|rush|worries|worry|problem|hurry|biggie)\b"
    r"|\bnot\s+a\s+problem\b|\bno\s+need\s+to\s+worry\b"
    r"|\b\w+n't\s+(?:just|only|merely|simply)\b|\bnot\s+(?:just|only|merely|simply|about)\b"
    r"|\bnot\s+sure\s+if\s+you\b"
    r"|\b(?:don't|dont|do\s+not)\s+want\s+to\s+(?:bother|bug|pester|take\s+up|overwhelm|spam)\b"
    r"|\bor\s+not\b|\bno\s+later\s+than\b"
    r"|\bif\s+(?:that|this|it|those|these|the\s+\w+)\s+(?:time\s+|day\s+|date\s+)?(?:doesn't|does\s+not|don't|"
    r"do\s+not|won't|will\s+not|isn't|is\s+not|no\s+longer|can't|cannot)\s+(?:\w+\s+)?(?:work|works|suit|suits|fit|fits)\b"
    r"|\bif\s+(?:you|we)\s+(?:can't|cannot|can\s+not|won't\s+be\s+able\s+to)\s+make\s+it\b|\bif\s+not\b"
    r"|\b(?:don't|dont|do\s+not)\s+forget\b|\bno\s+(?:olvide|olvides)\b"
    r"|\b(?:haven't|have\s+not|hadn't|didn't|did\s+not)\s+hear[d]?\s+back\b"
    r"|\b(?:won't|will\s+not|doesn't|does\s+not)\s+take\s+(?:long|much\s+time)\b"
    r"|\bno\s+(?:te|se)\s+preocupe[sn]?\b|\bno\s+hay\s+(?:prisa|apuro|problema)\b|\bsin\s+(?:prisa|presion|problema)\b"
    r"|\bno\s+dude[sn]?\b"
    r"|\bno\.\s*#?\s*(?=\d)|\bno\s*#\s*(?=\d)")  # "License No. 900001" is a number, not a "no"
_CLAUSE_END = re.compile(r"[.!?;:,\n—]")


# Spanish says one "no" with two words: "no cobramos nada", "no lo hago nunca".
_ES_DOUBLE_NEGATIVE = re.compile(r"\bno\b([^.!?;:,\n]{0,40}?)\b(?:nada|nunca|ningun[oa]?s?|nadie|jamas|tampoco)\b")


def _negations(folded: str) -> List[str]:
    """The negation words in folded text, leaving out set phrases and Spanish double negatives."""
    folded = _NEGATION_IDIOMS.sub(" ", folded)
    folded = _ES_DOUBLE_NEGATIVE.sub(lambda m: "no" + m.group(1), folded)
    return _NEGATION_RE.findall(folded)


def negation_count(text: str) -> int:
    """How many negations text has, leaving out the set phrases above."""
    return len(_negations(fold(prepare(text))))


_STOP_WORDS = set("""
the and you your for with this that will have are was were been can could would should our its it's i'm i'll
i've i'd you're you'll you've we're we'll they them their there here what when where which who how about
from into onto just also very really any all some more most much one two out over then than but yet
does did doing done has had his her him she he she's he's let's let get got make made want need like
los las del por para con una uno unos unas que como esta este estas estos ese esa sus usted ustedes
""".split())


def _content_words(folded_sentence: str) -> set:
    words = re.findall(r"[a-z0-9$%][a-z0-9$%'.,-]*[a-z0-9%]|[a-z0-9]", folded_sentence)
    out = set()
    for w in words:
        w = re.sub(r"'s$", "", w)
        if len(w) >= 3 and w not in _STOP_WORDS and not _NEGATION_RE.fullmatch(w) and not w.endswith("n't"):
            out.add(w)
    return out


def _plain_sentences(text: str) -> List[Tuple[str, str]]:
    """(sentence, folded sentence) pairs, split at full stops, ?, !, ; and line breaks."""
    out = []
    for part in re.split(r"(?<=[.!?;])\s+|\n+", prepare(text)):
        part = part.strip()
        if part:
            out.append((part, fold(part)))
    return out


def lost_negations(original: str, candidate: str) -> List[str]:
    """Sentences of the original whose "not" (or "no", "never", "sin") the rewrite lost.

    Counts the negations in both texts (set phrases like "no rush" and "don't
    hesitate" don't count, and "isn't" is the same as "is not"). When the
    rewrite has fewer, each original sentence with a negation is matched to
    the rewrite's closest sentence by its words; the ones whose match has fewer
    negations are listed. A sentence that plainly matches one in the rewrite
    with every negation gone (and no other sentence of the rewrite says "not"
    about the same thing) is listed even when the totals are equal."""
    o_sents = [(s, f, _negations(f)) for s, f in _plain_sentences(original)]
    c_sents = [(s, f, _negations(f)) for s, f in _plain_sentences(candidate)]
    o_total = sum(len(n) for _, _, n in o_sents)
    c_total = sum(len(n) for _, _, n in c_sents)
    c_words = [_content_words(f) for _, f, _ in c_sents]
    index: Dict[str, List[int]] = {}  # word -> the rewrite's sentences that have it
    for i, cw in enumerate(c_words):
        for w in cw:
            index.setdefault(w, []).append(i)
    strong: List[str] = []
    weak: List[str] = []
    for s, f, negs in o_sents:
        if not negs:
            continue
        words = _content_words(f)
        best, best_score, best_negs = None, 0.0, 0
        shared: Dict[int, int] = {}
        for w in words:
            for i in index.get(w, ()):
                shared[i] = shared.get(i, 0) + 1
        for i, k in shared.items():
            score = k / len(words)
            n = len(c_sents[i][2])
            if score > best_score or (score == best_score and n > best_negs):
                best, best_score, best_negs = i, score, n
        if best is not None and best_score >= 0.6 and len(words) >= 2 and best_negs == 0:
            # Unless the "not" moved to a sentence of its own about the same thing
            # ("Keep your policy until it's approved. Don't cancel it before then.").
            if not any(c_sents[i][2] for i in shared):
                strong.append(squash(s))
            elif c_total < o_total:
                weak.append(squash(s))
        elif best is None or best_score < 0.5 or best_negs < len(negs):
            weak.append(squash(s))
    if c_total < o_total:
        found = strong + [w for w in weak if w not in strong]
        if not found:
            found = [squash(s) for s, _, negs in o_sents if negs][:1]
    else:
        found = strong
    return [f if len(f) <= 300 else f[:297].rsplit(" ", 1)[0] + " ..." for f in found]


# What a value goes with: its period ("a month"), the option, plan, person or
# carrier it belongs to ("Option A", "the 10-year term", "Dana's", "Mutual of
# Omaha"), and for a time, its day.
_PERIOD_AFTER = re.compile(
    r"\s*(?:(?:a|an|per|each|every|/|al|por|cada|a\s+la)\s*)?"
    r"(month|mo|monthly|year|yr|yearly|annual|annually|week|weekly|day|daily|mes|mensual(?:es|mente)?|"
    r"ano|anual(?:es|mente)?|semana|semanal(?:es|mente)?|dia|diario)\b")
_PERIOD_BEFORE = re.compile(r"\b(monthly|yearly|annual|weekly|daily|mensual|anual|semanal)\s+(?:[\w$]+\s+){0,3}$")
_PERIOD_NORMAL = {"mo": "month", "monthly": "month", "mes": "month", "yr": "year", "yearly": "year", "annual": "year",
                  "annually": "year", "ano": "year", "weekly": "week", "semana": "week", "daily": "day", "dia": "day",
                  "diario": "day"}
_ORDINALS = {"first": "1", "1st": "1", "one": "1", "primer": "1", "primera": "1", "primero": "1", "uno": "1",
             "second": "2", "2nd": "2", "two": "2", "segunda": "2", "segundo": "2", "dos": "2",
             "third": "3", "3rd": "3", "three": "3", "tercer": "3", "tercera": "3", "tercero": "3", "tres": "3",
             "fourth": "4", "4th": "4", "four": "4", "cuarta": "4", "cuarto": "4", "cuatro": "4"}
_OPTION_LABEL_RE = re.compile(
    r"\b(?:option|plan|choice|quote|opcion)\s+(?:#\s*)?([a-d]|\d{1,2}|one|two|three|four|uno|dos|tres|cuatro)\b"
    r"|\b(first|second|third|fourth|1st|2nd|3rd|4th|primer|primera|segunda|segundo|tercer|tercera)\s+"
    r"(?:option|plan|one|quote|choice|policy|opcion|plan)\b"
    r"|\b(?:the|la|el)\s+(first|second|third|primera|segunda|tercera|primero|segundo|tercero)\b"
    r"|\b(\d{1,2})[- ]year(?:s)?(?:\s+(?:term|plan|policy|option|level\s+term))?\b"
    r"|\b(?:plazo|termino)\s+(?:de\s+)?(\d{1,2})\s+anos\b")
_POSSESSIVE_NAME_RE = re.compile(r"\b([A-ZÁÉÍÓÚÑ][a-záéíóúñ]+)['’]s\b")
_CLAUSE_SPLIT = re.compile(r"[.!?;\n]|,|\b(?:and|or|but|while|whereas|y|o|pero|mientras)\b")


def _clause_marks(text: str, folded: str) -> List[int]:
    marks = []
    for m in _CLAUSE_SPLIT.finditer(folded):
        if m.group(0) in ".," and text[m.end():m.end() + 1].isdigit():
            continue  # "$42.18" or "10,000"
        marks.append(m.start())
    return marks


def _value_pairings(text: str, items: List[dict], names: Optional[List[str]] = None) -> Dict[Tuple[str, str], Dict[str, set]]:
    """For each money, percent, number and time value: what it goes with in its
    clause. {key: {"period": {...}, "option": {...}, "day": {...}}} with labels
    as (normal form, as written)."""
    folded = fold(text)
    marks = _clause_marks(text, folded)
    labels: List[Tuple[int, int, str, str, str]] = []  # (start, end, type, normal, shown)
    for m in _OPTION_LABEL_RE.finditer(folded):
        g = next((x for x in m.groups() if x), "")
        if len(g) == 1 and g.isalpha() and not text[m.end() - 1].isupper():
            continue  # "an option a lot of people pick", "plan a call"
        if m.group(4) or m.group(5):
            normal = "term:" + g
        else:
            normal = "opt:" + _ORDINALS.get(g, g)
        labels.append((m.start(), m.end(), "option", normal, squash(text[m.start():m.end()])))
    not_names = set(getattr(_voice, "_NOT_NAME_WORDS", ())) | _GREETING_NOT_NAMES
    for m in _POSSESSIVE_NAME_RE.finditer(text):
        if fold(m.group(1)) not in not_names and not re.fullmatch(_WEEKDAY_ANY, fold(m.group(1))):
            labels.append((m.start(1), m.end(1), "option", "who:" + m.group(1), m.group(1)))
    for it in items:
        if it["kind"] in ("name", "carrier"):
            labels.append((it["start"], it["end"], "option", "who:" + squash(it["text"]), squash(it["text"])))
        elif it["kind"] in ("date", "relative_day"):
            labels.append((it["start"], it["end"], "day", "day:" + squash(it["text"]).lower(), squash(it["text"])))
    out: Dict[Tuple[str, str], Dict[str, set]] = {}
    for it in items:
        if it["kind"] not in ("money", "percent", "number", "time"):
            continue
        s, e = it["start"], it["end"]
        i = bisect.bisect_right(marks, s - 1)
        lo = marks[i - 1] if i > 0 else 0
        j = bisect.bisect_left(marks, e)
        hi = marks[j] if j < len(marks) else len(text)
        got: Dict[str, set] = {}
        if it["kind"] != "time":
            pm = _PERIOD_AFTER.match(folded, e)
            if pm and pm.end() <= hi:
                word = pm.group(1)
                got["period"] = {(_PERIOD_NORMAL.get(word, word if word in ("month", "year", "week", "day")
                                  else ("month" if word.startswith("mensual") else "year" if word.startswith("anual")
                                        else "week")), squash(text[pm.start():pm.end()]))}
            else:
                bm = _PERIOD_BEFORE.search(folded, max(lo, s - 60), s)
                if bm:
                    word = bm.group(1)
                    got["period"] = {(_PERIOD_NORMAL.get(word, "month" if word.startswith("mensual")
                                                         else "year" if word.startswith("anual") else "week"),
                                      text[bm.start(1):bm.end(1)])}
        want = ("day",) if it["kind"] == "time" else ("option",)
        best = None
        for ls, le, ltype, normal, shown in labels:
            if ltype not in want or ls < lo or le > hi or (ls < e and le > s):
                continue
            dist = s - le if le <= s else ls - e + 0.5  # a label before the value wins a tie
            if best is None or dist < best[0]:
                best = (dist, ltype, normal, shown)
        if best:
            got[best[1]] = {(best[2], best[3])}
        if got:
            slot = out.setdefault(_key(it["kind"], it["text"]), {})
            for k, v in got.items():
                slot.setdefault(k, set()).update(v)
    return out


def _facts(text: str, names: Optional[List[str]] = None) -> List[dict]:
    return find_locked(text, names=names, atomic_only=True)


def _claim_hits(text: str) -> List[Tuple[str, int, int]]:
    """(label, start, end) for each claim or pressure word in text (folded)."""
    folded = fold(prepare(text))
    hits = []
    for c in load_data().get("claim_words", []):
        for m in re.finditer(c["regex"], folded):
            hits.append((c["label"], m.start(), m.end()))
    return hits


def _clause_cut(text: str, lo: int, chunk: str, last: bool) -> Optional[int]:
    """Where the clause ends in chunk (text[lo:...]): the last clause mark, or the first one."""
    cut = None
    for m in _CLAUSE_END.finditer(chunk):
        nxt = lo + m.start() + 1
        if m.group(0) in ".," and nxt < len(text) and text[nxt:nxt + 1].isdigit():
            continue  # "$42.18" or "10,000", not the end of a clause
        if not last:
            return m.start()
        cut = m.end()
    return cut


def _negated(text: str, folded: str, start: int, end: int) -> bool:
    """True when a negation sits in the same clause as text[start:end]: within four
    words before it ("can't do Thursday") or three words after ("Thursday doesn't work")."""
    lo = max(0, start - 120)
    before = folded[lo:start]
    cut = _clause_cut(text, lo, before, last=True)
    if cut is not None:
        before = before[cut:]
    before = _NEGATION_IDIOMS.sub(" ", before)
    if _NEGATION_RE.search(" ".join(before.split()[-4:])):
        return True
    after = folded[end:end + 80]
    cut = _clause_cut(text, end, after, last=False)
    if cut is not None:
        after = after[:cut]
    after = _NEGATION_IDIOMS.sub(" ", after)
    return _NEGATION_RE.search(" ".join(after.split()[:3])) is not None


def _labels(text: str, items: List[dict]) -> Dict[Tuple[str, str], set]:
    """The nearest label word ("premium", "coverage", "review") before each value, in its sentence."""
    folded = fold(text)
    labels = [fold(w) for w in load_data().get("fact_labels", [])]
    rx = re.compile(r"\b(" + "|".join(sorted((re.escape(w) for w in labels), key=len, reverse=True)) + r")\b") \
        if labels else None
    out: Dict[Tuple[str, str], set] = {}
    if rx is None:
        return out
    for it in items:
        if it["kind"] not in ("money", "percent", "date", "time", "number"):
            continue
        lo = max(0, it["start"] - 100)
        chunk = folded[lo:it["start"]]
        cut = 0
        for m in re.finditer(r"[.!?;\n]\s", chunk):
            cut = m.end()
        found = list(rx.finditer(chunk[cut:]))
        if found:
            out.setdefault(_key(it["kind"], it["text"]), set()).add(found[-1].group(1))
    return out


def diff_facts(original: str, candidate: str, names: Optional[List[str]] = None,
               allowed: Optional[List[str]] = None, channel: Optional[str] = None) -> Tuple[List[dict], List[dict]]:
    """What the rewrite added, and what it changed, compared with the original.

    added:   facts (numbers, money, percentages, dates, weekdays, times, phones,
             emails, links, carriers, number words, names on file) the original
             didn't have, or has fewer times; and claim or pressure words
             ("guaranteed", "investment", "act now") the original didn't have.
             A phone, email, link or name from `allowed` (the agent's own
             sign-off and contact details, the voice file) may be added.
    changed: a value now sitting next to a different label than before (two
             amounts or dates swapped), a value that changed its period ("a
             month" to "a year"), its option, plan, person or carrier
             ("Option A", "the 10-year term", "Dana's", "Mutual of Omaha")
             or, for a time, its day; a fact said
             fewer times than in the original; and a "not" or "no" the rewrite
             lost (fewer negations than the original, or a sentence that kept
             its words but lost its "not").
    """
    original = prepare(original)
    candidate = prepare(candidate)
    o_items = _facts(original, names)
    # A name counts as added only when it's a name on file the original never
    # had, and not the rewrite's own greeting ("Hi Dana,").
    on_file = {squash(n) for n in names or []}
    greeting = {squash(m.group(1)) for m in _GREETING_RE.finditer(candidate)}
    c_items = [it for it in _facts(candidate, names)
               if it["kind"] != "name" or (squash(it["text"]) in on_file and squash(it["text"]) not in greeting)]
    o_count: Dict[Tuple[str, str], int] = {}
    c_count: Dict[Tuple[str, str], int] = {}
    shown: Dict[Tuple[str, str], Tuple[str, str]] = {}
    for it in o_items:
        k = _key(it["kind"], it["text"])
        o_count[k] = o_count.get(k, 0) + 1
    for it in c_items:
        k = _key(it["kind"], it["text"])
        c_count[k] = c_count.get(k, 0) + 1
        shown.setdefault(k, (it["kind"], squash(it["text"])))
    free = set()
    for a in allowed or []:
        for it in _facts(a, names):
            if it["kind"] in ("phone", "email", "link", "name"):
                free.add(_key(it["kind"], it["text"]))

    added: List[dict] = []
    changed: List[dict] = []
    for k, n in c_count.items():
        was = o_count.get(k, 0)
        if n <= was or (was == 0 and k in free):
            continue
        if was and channel == "script" and k[0] in ("phone", "name"):
            continue  # a voicemail says the number twice
        if was and k[0] == "name":
            continue  # saying a person's name again isn't a new fact
        kind, value = shown[k]
        if was == 0:
            added.append({"kind": kind, "text": value})
        else:
            added.append({"kind": kind, "text": value, "times": n, "original_times": was})
    for it in o_items:
        k = _key(it["kind"], it["text"])
        if 0 < c_count.get(k, 0) < o_count[k] and k[0] != "name" \
                and not any(c.get("kind") == "count" and c["text"] == squash(it["text"]) for c in changed):
            changed.append({"kind": "count", "text": squash(it["text"]), "times": c_count[k],
                            "original_times": o_count[k]})

    o_claims: Dict[str, int] = {}
    for label, _, _ in _claim_hits(original):
        o_claims[label] = o_claims.get(label, 0) + 1
    c_claims: Dict[str, int] = {}
    c_claim_text: Dict[str, str] = {}
    for label, s, e in _claim_hits(candidate):
        c_claims[label] = c_claims.get(label, 0) + 1
        c_claim_text.setdefault(label, candidate[s:e])
    for label, n in c_claims.items():
        if n > o_claims.get(label, 0):
            added.append({"kind": "claim", "text": c_claim_text[label]})

    # Swapped values: a value now sits by a label that belonged to another value of the same kind.
    o_lab = _labels(original, o_items)
    c_lab = _labels(candidate, c_items)
    for k, now in c_lab.items():
        before = o_lab.get(k)
        if not before or now & before:
            continue
        for other, other_labels in o_lab.items():
            if other != k and other[0] == k[0] and other_labels & now:
                changed.append({"kind": "swapped", "text": shown[k][1], "was": sorted(before)[0],
                                "now": sorted(now)[0]})
                break

    # A value's pairing changed: its period, its option, plan or person, or a time's day.
    o_pair = _value_pairings(original, o_items)
    c_pair = _value_pairings(candidate, c_items)
    reported = {(c["text"]) for c in changed if c["kind"] == "swapped"}
    for k, slots in c_pair.items():
        before_slots = o_pair.get(k, {})
        for ptype in ("period", "option", "day"):
            now = slots.get(ptype)
            before = before_slots.get(ptype)
            if not now or not before:
                continue
            now_n = {n for n, _ in now}
            before_n = {n for n, _ in before}
            if now_n & before_n:
                continue
            if ptype != "period":
                # Only when the new label belonged to another value in the original: a swap,
                # not a label the rewrite put in its own words.
                others = set()
                for other, oslots in o_pair.items():
                    if other != k and other[0] == k[0]:
                        others |= {n for n, _ in oslots.get(ptype, set())}
                if not (now_n & others):
                    continue
            text = shown[k][1] if k in shown else k[1]
            if text in reported:
                continue
            reported.add(text)
            changed.append({"kind": "swapped", "text": text, "was": sorted(before)[0][1], "now": sorted(now)[0][1]})

    # A lost "not": fewer negations than the original (set phrases like "no rush" left out).
    o_fold, c_fold = fold(original), fold(candidate)
    if negation_count(candidate) >= negation_count(original):
        for sentence in lost_negations(original, candidate):
            changed.append({"kind": "negation", "text": sentence})
        return added, changed
    # The precise message first: a negation right by a fact or a claim word that the rewrite dropped.
    o_fold, c_fold = fold(original), fold(candidate)
    anchors_o: Dict[Tuple[str, str], bool] = {}
    anchors_c: Dict[Tuple[str, str], bool] = {}
    labels_shown: Dict[Tuple[str, str], str] = {}
    for it in o_items:
        k = _key(it["kind"], it["text"])
        anchors_o[k] = anchors_o.get(k, False) or _negated(original, o_fold, it["start"], it["end"])
        labels_shown.setdefault(k, squash(it["text"]))
    for label, s, e in _claim_hits(original):
        k = ("claim", label)
        anchors_o[k] = anchors_o.get(k, False) or _negated(original, o_fold, s, e)
        labels_shown.setdefault(k, label)
    for it in c_items:
        k = _key(it["kind"], it["text"])
        anchors_c[k] = anchors_c.get(k, False) or _negated(candidate, c_fold, it["start"], it["end"])
    for label, s, e in _claim_hits(candidate):
        k = ("claim", label)
        anchors_c[k] = anchors_c.get(k, False) or _negated(candidate, c_fold, s, e)
    near = []
    for k, neg in anchors_o.items():
        if neg and k in anchors_c and not anchors_c[k]:
            changed.append({"kind": "negation", "text": labels_shown[k]})
            near.append(fold(labels_shown[k]))
    for sentence in lost_negations(original, candidate):
        if not any(n in fold(sentence) for n in near):
            changed.append({"kind": "negation", "text": sentence})
    return added, changed


# ---------------------------------------------------------------- the agent's data folder

def _read_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def parse_disclaimers(md: str) -> List[str]:
    """Disclaimer texts from a disclaimers page: the Text column of a table, bullets,
    quoted lines, or (with neither) each plain line."""
    md = prepare(md)
    out: List[str] = []
    text_col = None
    saw_list = False
    for line in md.split("\n"):
        s = line.strip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if text_col is None:
                low = [fold(c) for c in cells]
                if "text" in low:
                    text_col = low.index("text")
                    saw_list = True  # a disclaimers table, even an empty one
                continue
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if text_col < len(cells) and cells[text_col]:
                out.append(cells[text_col])
            saw_list = True
            continue
        m = re.match(r"^(?:[-*+]|\d+[.)]|>)\s+(.*\S)", s)
        if m:
            out.append(m.group(1))
            saw_list = True
    if not saw_list:
        out = [l.strip() for l in md.split("\n")
               if l.strip() and not l.strip().startswith(("#", "---", "|")) and ":" not in l.strip()[:20]]
    cleaned = []
    for d in out:
        d = d.strip().strip("`").strip()
        if len(d) >= 2 and d[0] in "\"“'" and d[-1] in "\"”'":
            d = d[1:-1].strip()
        if len(d.split()) >= 2 and d not in cleaned:
            cleaned.append(d)
    return cleaned


def _section(md: str, heading_rx: str) -> str:
    lines = prepare(md).split("\n")
    out = []
    inside = False
    for line in lines:
        if line.startswith("#"):
            inside = re.match(r"^#{1,4}\s+" + heading_rx, fold(line.strip())) is not None
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def _frontmatter(md: str) -> List[Tuple[str, str]]:
    """Flat key: value pairs from a file's frontmatter, list items included."""
    md = prepare(md)
    if not md.startswith("---"):
        return []
    end = md.find("\n---", 3)
    out = []
    for line in (md[3:end] if end > 0 else "").split("\n"):
        m = re.match(r"^\s*-?\s*([A-Za-z_]+):\s*\"?([^\"\n#]*)\"?", line)
        if m and m.group(2).strip():
            out.append((m.group(1), m.group(2).strip()))
    return out


def load_context(data_dir: Path) -> dict:
    """What the check needs from the agent's data folder.

    disclaimers: every disclaimer from agent/disclaimers.md and the "Disclaimers
                 I'm required to use" part of rules/compliance-profile.md.
    names:       the names on file (voice.names_on_file: households, leads,
                 the CSV CRM, recruits, team), each full name and its words,
                 and the agent's own name, preferred name and agency. Single
                 words that are also everyday words ("Will", "Hope") are only
                 locked as part of a full name (see find_locked).
    allowed:     the agent's own contact details (phone, email, website,
                 license numbers, NPN), which a sign-off may add.
    Reads only; never writes.
    """
    data_dir = Path(data_dir)
    disclaimers: List[str] = []
    page = data_dir / "agent" / "disclaimers.md"
    if page.is_file():
        disclaimers += parse_disclaimers(_read_text(page))
    profile = data_dir / "rules" / "compliance-profile.md"
    if profile.is_file():
        part = _section(_read_text(profile), r"(?:disclaimers|disclosures|avisos)\b")
        if part.strip():
            disclaimers += [d for d in parse_disclaimers(part) if d not in disclaimers]

    names: List[str] = []

    def add_name(*parts: str) -> None:
        for p in parts:
            p = squash(p or "").strip("\"' ")
            if len(p) >= 2 and p[0].isupper() and p not in names:
                names.append(p)

    # One reader for names on file, shared with the brand voice tool (voice.py).
    try:
        on_file = _voice.names_on_file(data_dir)
    except Exception:
        on_file = []
    for full in on_file:
        add_name(full, *str(full or "").split())

    allowed: List[str] = []
    try:
        own = _voice.agent_own_names(data_dir)
        own_names = [str(w) for w in list(own.get("keep") or []) + list(own.get("signoff") or []) if str(w).strip()]
    except Exception:
        own_names = []
    agent = data_dir / "agent" / "profile.md"
    if agent.is_file():
        pairs = _frontmatter(_read_text(agent))
        for key, value in pairs:
            if key in ("name", "agency_name", "preferred_name", "goes_by", "first_name", "last_name"):
                add_name(value, *(value.split() if key != "agency_name" else []))
                allowed.append(value)  # the agent's own name and agency may go in a sign-off
            elif key in ("phone", "email", "website", "npn", "license_number"):
                allowed.append(value)
    return {"disclaimers": disclaimers, "names": names, "allowed": allowed, "own_names": own_names}


# ---------------------------------------------------------------- the voice file

_NEGATION_START = re.compile(r"^(?:no|never|nothing|don't|do not|i don't|i never|avoid|not|nunca|nada|evito)\b", re.I)


def never_say(voice_text: str) -> List[str]:
    """Phrases from the voice file's "Things I never say" list.

    Quoted words in a bullet are phrases to avoid ("No pressure lines, and
    nothing like "guaranteed approval"" gives "guaranteed approval"). A short
    bare bullet that isn't a rule ("Hope this finds you well") is itself the
    phrase. Rules with nothing quoted ("No emojis") have their own checks.
    """
    lines = prepare(voice_text).split("\n")
    phrases: List[str] = []
    inside = False
    for line in lines:
        if line.startswith("#"):
            inside = bool(re.match(r"^#{2,3}\s+(things i never say|never say|lo que nunca digo)\b", line.strip(), re.I))
            continue
        if not inside:
            continue
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$", line)
        if not m:
            continue
        bullet = m.group(1)
        quoted = [next(g for g in q.groups() if g is not None) for q in _QUOTE_RE.finditer(bullet)]
        if quoted:
            phrases.extend(q.strip() for q in quoted if q.strip())
        elif not _NEGATION_START.search(bullet) and len(bullet.split()) <= 8:
            phrases.append(bullet.strip().rstrip(".!"))
    out = []
    for p in phrases:
        if p and p.lower() not in [o.lower() for o in out]:
            out.append(p)
    return out


def own_phrases(voice_text: str) -> List[str]:
    """Phrases from the voice file's "Words and phrases I use" list (and its
    Spanish twin). They're the agent's own words, so the check never flags them."""
    lines = prepare(voice_text).split("\n")
    phrases: List[str] = []
    inside = False
    for line in lines:
        if line.startswith("#"):
            inside = bool(re.match(r"^#{2,4}\s+(?:words\s+and\s+phrases\s+i\s+use|phrases\s+i\s+use|words\s+i\s+use|"
                                   r"palabras\s+y\s+frases\s+que\s+uso|frases\s+que\s+uso)\b", fold(line.strip())))
            continue
        if not inside:
            continue
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$", line)
        if not m:
            continue
        bullet = m.group(1)
        quoted = [next(g for g in q.groups() if g is not None) for q in _QUOTE_RE.finditer(bullet)]
        if quoted:
            phrases.extend(q.strip().rstrip(".!,") for q in quoted if q.strip())
        elif len(bullet.split()) <= 12:
            phrases.append(bullet.strip().rstrip(".!,"))
    return [p for p in phrases if p]


# ---------------------------------------------------------------- flags

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U0001F1E6-\U0001F1FF☀-➿⬀-⯿⌀-⏿←-⇿"
    "■-◿⤴⤵〰〽㊗㊙️‍⃣]+")
_EMDASH_RE = re.compile(r"—| – | -- ")
_HASHTAG_RE = re.compile(r"(?<![\w#&])#[A-Za-zÀ-ɏ][\wÀ-ɏ]*")
_HEADING_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s+\S.*|\*\*[^*\n]+\*\*:?\s*|__[^_\n]+__:?\s*)$", re.M)
_LABEL_COLON_RE = re.compile(r"^\s*[A-Za-zÀ-ɏ][A-Za-zÀ-ɏ' ]{0,40}:\s*$", re.M)
_SMALL_WORDS = {"a", "an", "the", "of", "and", "or", "for", "to", "in", "on", "at", "by", "with", "from", "y",
                "de", "la", "el", "en", "a", "con", "por", "para", "los", "las", "del", "is", "as"}


class _Spans:
    """Locked spans (they may overlap), for a quick "is this inside one?" test."""

    def __init__(self, spans: List[Tuple[int, int]]):
        spans = sorted(spans)
        self.starts = [a for a, _ in spans]
        self.reach: List[int] = []
        best = -1
        for _, b in spans:
            best = max(best, b)
            self.reach.append(best)

    def contains(self, start: int, end: int) -> bool:
        i = bisect.bisect_right(self.starts, start)
        return i > 0 and self.reach[i - 1] >= end


class _Flags:
    def __init__(self, text: str, skip: List[Tuple[int, int]]):
        self.text = text
        self.skip = _Spans(skip)
        self.items: Dict[Tuple[str, str], dict] = {}

    def add(self, kind: str, start: int, end: int, label: Optional[str] = None) -> None:
        if start < end and self.skip.contains(start, end):
            return  # inside a locked part: it can't be changed, so it isn't flagged
        shown = label if label is not None else self.text[start:end]
        key = (kind, fold(shown))
        if key in self.items:
            self.items[key]["count"] += 1
            return
        self.items[key] = {"kind": kind, "text": shown, "line": line_of(self.text, start), "count": 1, "_pos": start}

    def out(self) -> List[dict]:
        """In the order they appear in the draft."""
        ordered = sorted(self.items.values(), key=lambda f: (f["_pos"], FLAG_KINDS.index(f["kind"])))
        return [{k: v for k, v in f.items() if k != "_pos"} for f in ordered]


def _sentences(text: str, skip: List[Tuple[int, int]]) -> List[str]:
    """Body sentences for the rhythm check. Greetings, sign-offs and locked lines are left out."""
    spans = _Spans(skip)
    out = []
    pos = 0
    for line in text.split("\n"):
        start = pos
        pos += len(line) + 1
        stripped = line.strip()
        if not stripped:
            continue
        if spans.contains(start + line.find(stripped), start + len(line)):
            continue
        has_end = re.search(r"[.!?]", stripped) is not None
        if not has_end and len(stripped.split()) <= 4:
            continue
        for chunk in re.split(r"(?<=[.!?])\s+", stripped):
            words = re.findall(r"[\w'’$%-]+", chunk)
            if words:
                out.append(chunk)
    return out


def _triplet_items(lang_data: dict, text: str) -> List[int]:
    """Where each "X, Y, and Z" list of abstract words starts.

    A list counts only when two of its three items are big abstract words
    (trust, clarity, peace of mind), so a list of carriers or products never does."""
    abstract = {fold(w) for w in lang_data.get("abstract_words", [])}
    joiners = "|".join(lang_data.get("list_joiners", ["and", "or"]))
    item = r"[a-zà-ÿ'-]+(?:\s+[a-zà-ÿ'-]+){0,2}"
    rx = re.compile(r"(" + item + r"),\s+(" + item + r"),?\s+(?:" + joiners + r")\s+(" + item + r")")
    folded = fold(text)

    def is_abstract(phrase: str) -> bool:
        words = phrase.split()
        if not words:
            return False
        cands = {phrase, words[-1], words[0], " ".join(words[-3:]), " ".join(words[:3])}
        for n in (2, 3):
            if len(words) >= n:
                cands.add(" ".join(words[:n]))
                cands.add(" ".join(words[-n:]))
        return any(c in abstract for c in cands)

    found = []
    for m in rx.finditer(folded):
        parts = [m.group(1), m.group(2), m.group(3)]
        if sum(1 for p in parts if is_abstract(p)) >= 2:
            found.append(m.start())
    return found


_LINE_EDGE = ".,;:!?\"'“”‘’()[]*-–—|/ \t"


def _line_key(line: str) -> str:
    """A line or phrase as compared with the voice file: folded, one space, no edge punctuation or quotes."""
    return squash(fold(prepare(line))).strip(_LINE_EDGE)


def _own_line_spans(text: str, own: Optional[List[str]], own_names: Optional[List[str]]) -> List[Tuple[int, int]]:
    """Lines that are the agent's own: a whole line that is one of the voice file's
    own phrases (the sign-off "Avery, Lone Star Legacy Planning"), or a line made
    only of the agent's own names and business name ("Avery Collins | Lone Star
    Legacy Planning"). Style flags never land on them."""
    phrases = {_line_key(p) for p in own or [] if _line_key(p)}
    name_words = {fold(w).strip("'’-") for n in own_names or [] for w in re.findall(r"[^\W\d_][\w'’-]*", str(n))}
    name_words.discard("")
    out: List[Tuple[int, int]] = []
    pos = 0
    for line in text.split("\n"):
        start = pos
        pos += len(line) + 1
        key = _line_key(line)
        if not key:
            continue
        mine = key in phrases
        if not mine and name_words:
            words = [fold(w).strip("'’-") for w in re.findall(r"[\w'’&-]+", line)]
            words = [w for w in words if w and w != "&"]
            mine = bool(words) and any(w in name_words for w in words) \
                and all(w in name_words or w in _SMALL_WORDS for w in words)
        if mine:
            lead = len(line) - len(line.lstrip())
            out.append((start + lead, start + len(line.rstrip())))
    return out


def find_flags(text: str, lang: str, channel: Optional[str] = None, avoid: Optional[List[str]] = None,
               own: Optional[List[str]] = None, own_names: Optional[List[str]] = None) -> List[dict]:
    """Every machine-sounding item in text. avoid: the voice file's never-say
    phrases (flagged). own: its "Words and phrases I use" (never flagged), and
    a whole line that is one of them (the agent's sign-off) gets no style flag
    at all. own_names: the agent's own name words and business name (from the
    data folder's profile); a line made only of those gets no style flag."""
    text = prepare(text)
    folded = fold(text)
    data = load_data()
    th = data["thresholds"]
    lang_data = data.get(lang, data["en"])
    skip = [(i["start"], i["end"]) for i in find_locked(text)
            if i["kind"] in ("quote", "opt_out", "disclaimer", "address", "email", "link", "footer")]
    skip += _own_line_spans(text, own, own_names)
    flags = _Flags(text, skip)

    mine = [fold(p) for p in own or []]

    def is_mine(found: str) -> bool:
        """The agent's own words from the voice file ("Let's touch base") are never flagged."""
        rx = _phrase_regex(fold(found))
        return any(re.search(rx, p) for p in mine)

    for word in lang_data["stock_words"]:
        if is_mine(word):
            continue
        for m in re.finditer(_phrase_regex(fold(word)), folded):
            flags.add("stock_word", m.start(), m.end())
    phrase_spans: List[Tuple[int, int]] = []
    for phrase in sorted(lang_data["stock_phrases"], key=len, reverse=True):
        if is_mine(phrase):
            continue
        for m in re.finditer(_phrase_regex(fold(phrase)), folded):
            if any(a <= m.start() and m.end() <= b for a, b in phrase_spans):
                continue  # "hope this finds you well" inside "I hope this finds you well": one flag
            phrase_spans.append((m.start(), m.end()))
            flags.add("stock_phrase", m.start(), m.end())
    for pat in lang_data.get("patterns", []):
        for m in re.finditer(pat["regex"], folded):
            if is_mine(m.group(0)):
                continue
            flags.add("stock_phrase", m.start(), m.end(), pat["label"])

    for m in _EMDASH_RE.finditer(text):
        flags.add("em_dash", m.start(), m.end(), "—" if "—" in m.group(0) else m.group(0).strip())
    for m in _EMOJI_RE.finditer(text):
        if m.group(0) in ("‍", "️"):
            continue
        flags.add("emoji", m.start(), m.end())

    bangs = [m for m in re.finditer(r"!{2,}|[!?]*!\?[!?]*|\?!", text)]
    for m in bangs:
        flags.add("exclaim", m.start(), m.end())
    total = sum(1 for i, ch in enumerate(text) if ch == "!" and not flags.skip.contains(i, i + 1))
    if total > th["exclaim_max_total"]:
        first = text.find("!")
        flags.add("exclaim", first, first + 1, "%d exclamation marks" % total)

    triplets = _triplet_items(lang_data, text)
    if len(triplets) >= th["rule_of_three_min_triplets"]:
        flags.add("rule_of_three", triplets[0], triplets[0],
                  "%d lists of three big words (\"X, Y and Z\")" % len(triplets))

    for m in _HEADING_RE.finditer(text):
        flags.add("heading_in_message", m.start(), m.end(), m.group(0).strip())
    if channel == "text":
        for m in _LABEL_COLON_RE.finditer(text):
            flags.add("heading_in_message", m.start(), m.end(), m.group(0).strip())

    tags = [m for m in _HASHTAG_RE.finditer(text) if not flags.skip.contains(m.start(), m.start() + 1)]
    if len(tags) >= th["hashtag_wall_min"]:
        flags.add("hashtag_wall", tags[0].start(), tags[0].start(), " ".join(t.group(0) for t in tags))

    lines = text.split("\n")
    last_body = -1
    for idx, line in enumerate(lines):
        if re.search(r"[.!?]\s*$", line.strip()):
            last_body = idx
    pos = 0
    for idx, line in enumerate(lines):
        start = pos
        pos += len(line) + 1
        stripped = line.strip()
        if idx >= last_body or not stripped or re.search(r"[.!?,;]$", stripped):
            continue
        if fold(stripped).startswith(("subject:", "asunto:")):
            continue  # many people capitalize a subject line; only body lines count
        words = [w for w in re.findall(r"[^\s]+", stripped) if re.search(r"[A-Za-zÀ-ɏ]", w)]
        if len(words) < th["title_case_min_words"]:
            continue
        big = [w for w in words if fold(w.strip("\"'()")) not in _SMALL_WORDS]
        if len(big) >= th["title_case_min_words"] - 1 and all(w.strip("\"'(")[:1].isupper() for w in big) \
                and not stripped.isupper():
            flags.add("title_case_line", start, start + len(line), stripped)

    sents = _sentences(text, skip)
    if len(sents) >= th["flat_rhythm_min_sentences"]:
        counts = [len(re.findall(r"[\w'’$%-]+", s)) for s in sents]
        mean = statistics.mean(counts)
        spread = statistics.pstdev(counts) / mean if mean else 0
        if mean >= th["flat_rhythm_min_mean_words"] and spread < th["flat_rhythm_max_spread"]:
            flags.add("flat_rhythm", 0, 0, "%d sentences all about %d words long" % (len(counts), round(mean)))

    for phrase in avoid or []:
        for m in re.finditer(_phrase_regex(fold(phrase)), folded):
            flags.add("voice_avoid", m.start(), m.end())
    return flags.out()


# ---------------------------------------------------------------- length

def length_info(text: str, channel: Optional[str]) -> dict:
    text = prepare(text).strip()
    words = len(text.split())
    chars = len(text)
    note = None
    limits = load_data()["thresholds"]["length"].get(channel or "", {})
    names = {"text": "a text", "linkedin": "a LinkedIn post", "social": "a social post",
             "email": "an email", "script": "a voicemail or video script"}
    if "chars" in limits and chars > limits["chars"]:
        note = "Long for %s: %d characters, and about %d is usual." % (names[channel], chars, limits["chars"])
    elif "words" in limits and words > limits["words"]:
        note = "Long for %s: %d words, and about %d is usual." % (names[channel], words, limits["words"])
    return {"words": words, "chars": chars, "note": note}


# ---------------------------------------------------------------- the whole check

def check(text: str, original: Optional[str] = None, channel: Optional[str] = None,
          voice_text: Optional[str] = None, lang: Optional[str] = None,
          context: Optional[dict] = None) -> dict:
    """The whole check. context comes from load_context(data folder), or is None."""
    text = prepare(text)
    context = context or {}
    disclaimers = context.get("disclaimers") or []
    names = context.get("names") or []
    used_lang = lang or detect_lang(text)
    avoid = never_say(voice_text) if voice_text else []
    own = own_phrases(voice_text) if voice_text else []
    flags = find_flags(text, used_lang, channel, avoid, own, context.get("own_names") or [])
    locked: List[dict] = []
    added: List[dict] = []
    changed: List[dict] = []
    if original is not None:
        locked = compare_locked(original, text, disclaimers=disclaimers, names=names)
        allowed = list(context.get("allowed") or [])
        if voice_text:
            allowed.append(voice_text)
        added, changed = diff_facts(original, text, names=names, allowed=allowed, channel=channel)
    locked_ok = all(i["kept"] for i in locked)
    result = {
        "ok": not flags and locked_ok and not added and not changed,
        "lang": used_lang,
        "channel": channel,
        "flags": flags,
        "locked": locked,
        "locked_ok": locked_ok,
        "locked_checked": original is not None,
        "added": added,
        "changed": changed,
        "data_folder_used": bool(context),
        "length": length_info(text, channel),
    }
    result["summary"] = summary(result)
    return result


def summary(result: dict) -> str:
    parts = []
    if result["ok"]:
        parts.append("Reads like a person wrote it")
        if result["locked_checked"]:
            parts.append("and every locked part came through word for word, with nothing added or changed that "
                         "the check can see")
        line = " ".join(parts) + "."
    else:
        bits = []
        if result["flags"]:
            n = len(result["flags"])
            bits.append("%d thing%s to fix" % (n, "" if n == 1 else "s"))
        missing = [i for i in result["locked"] if not i["kept"]]
        if missing:
            bits.append("%d locked part%s changed or missing" % (len(missing), "" if len(missing) == 1 else "s"))
        if result.get("added"):
            n = len(result["added"])
            bits.append("%d thing%s added that the original didn't say" % (n, "" if n == 1 else "s"))
        if result.get("changed"):
            n = len(result["changed"])
            bits.append("%d fact%s changed" % (n, "" if n == 1 else "s"))
        line = "Not ready yet: " + ", ".join(bits[:-1]) + (" and " if len(bits) > 1 else "") + bits[-1] + "."
    if not result["locked_checked"]:
        line += " No original was given, so locked parts weren't compared."
    if result["length"]["note"]:
        line += " " + result["length"]["note"]
    return line
