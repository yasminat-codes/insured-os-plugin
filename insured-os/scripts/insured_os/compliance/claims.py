"""Second-pass content checks for wording the first pass in content.py let through.

Added 2026-11-22 after the sales-coach re-gate found everyday lines that passed the
shared check with no finding at all ("I can get you approved.", "It's FDIC insured.",
"Your cash value is invested in the S&P 500", "I need an answer today.", "She's in
hospice", "She has MS", "Her PIN is 4821"). Six groups:

1. Approval and claim-payment promises ("I can get you approved", "they never deny claims").
2. Deposit-insurance claims (FDIC, SIPC, NCUA, "federally insured", "guaranteed by the
   government") about insurance or annuities. Saying a product is NOT FDIC insured is the
   standard disclosure and passes.
3. Cash value, an IUL or premiums described as invested in the market, an index or stocks.
   A variable product really is invested in subaccounts, so a sentence about one passes.
4. Promised returns the first pass missed ("6 to 8 percent a year", "double your money",
   "you'll have a million dollars by 65"), pressure that works against the client ("just sign
   and read it later", "put no on that question") and artificial urgency in a sales message
   ("I need an answer today").
5. Health details and paraphrases not on the first pass's lists (hospice, MS, blood thinners,
   a pacemaker, "she's expecting", "her sugar was 280"). Same channel rules as content.scan_health.
6. Private numbers: a PIN or security code, the last four of an SSN, a date of birth (taken out),
   and card or account endings or a third person's birthday (a warn).

Existing finding codes only: BANNED_CLAIM and SENSITIVE_DATA. Severity follows docs/07:
"fixed" when there's a safe rewrite, "blocked" when the meaning is plain and nothing safe can
stand in, "warn" with a reword hint when context decides. Ordinary insurance language must pass
(tests/unit/test_compliance_claim_gaps.py keeps a list of more than 60 such sentences).

Everything here is pure text work: no files, no clock. This is not legal advice.
"""

import re
from typing import Callable, List, Optional, Tuple

from . import content as _c

REDACTED = _c.REDACTED
_I = re.I

# ---------------------------------------------------------------- shared helpers


def _sentence(m: "re.Match") -> str:
    return _c._sentence_of(m)


def _before(m: "re.Match") -> str:
    return _c._before_in_sentence(m)


_NEG_BEFORE = re.compile(r"\b(?:not|isn['’]?t|aren['’]?t|wasn['’]?t|never|no|neither|nor|unlike|without|nothing)\b(?:\W+\w+){0,3}?\W*$", _I)


def _negated_right_before(m: "re.Match") -> bool:
    """ "not FDIC insured", "isn't insured by the FDIC", "unlike a CD, which is FDIC insured"."""
    return bool(_NEG_BEFORE.search(_before(m)[-40:]))


class _Pattern:
    """One wording pattern. repl (a string or a function of the match) makes it "fixed"; without one the
    severity is blocked or warn. skip(match) -> True leaves a match alone. sales_only limits it to sales
    messages (purpose marketing, quote, recruiting or none, or words that read as selling)."""

    def __init__(self, code: str, pattern: str, severity: str, message: str, fix: str, repl=None,
                 skip: Optional[Callable[["re.Match"], bool]] = None, sales_only: bool = False, flags: int = _I):
        self.code = code
        self.re = re.compile(pattern, flags)
        self.severity = severity
        self.message = message
        self.fix = fix
        self.repl = repl
        self.skip = skip
        self.sales_only = sales_only

    def first(self, text: str) -> Optional["re.Match"]:
        for m in self.re.finditer(text or ""):
            if not (self.skip and self.skip(m)):
                return m
        return None


# ---------------------------------------------------------------- 1. approval and claim payment

_APPROVAL = "No one can promise approval. The carrier decides after underwriting."
_APPROVED_FIX = ("Say what you'll do instead, like \"I'll help you apply and walk you through what the carrier asks.\" "
                 "If the carrier already approved the application, say that: \"The carrier approved your application.\"")
_MODAL = r"(?:['’]ll|\s+will|\s+can|\s+could|['’]m\s+going\s+to|\s+am\s+going\s+to|['’]re\s+going\s+to|\s+are\s+going\s+to|\s+should\s+be\s+able\s+to|\s+can\s+definitely)"
_HELP_APPLY = r"(?P<lead>\b(?:I|we)" + _MODAL + r"\s+(?:(?:definitely|easily|absolutely|surely|still|probably|totally)\s+)?)"


def _get_you_approved_repl(m: "re.Match") -> str:
    return m.group("lead") + "help you apply"


_QUALIFY_NOT_PROMISE_BEFORE = re.compile(
    r"(?:\b(?:if|whether|do|does|did|see|check|how|why|what|which|when|until|unless|plans?|options?|coverage|amount|"
    r"benefits?|everything|anything|that|might|may|could|probably|likely)\s+(?:\w+\s+)?)$", _I)


def _qualify_not_promise(m: "re.Match") -> bool:
    before = _before(m)
    return bool(_QUALIFY_NOT_PROMISE_BEFORE.search(before) or _c._hedged(m) or before.rstrip().endswith("?")
                or re.match(r"\s+for\s*[.?!]?\s*$", m.string[m.end():]) or m.string[m.end():].lstrip().startswith("?"))


APPROVAL_PATTERNS: List[_Pattern] = [
    # "I can get you approved", "we'll get you approved, no problem", "I'll make sure you get approved"
    _Pattern("BANNED_CLAIM",
             _HELP_APPLY + r"(?:get\s+you\s+(?:approved|accepted|qualified|through\s+underwriting)"
             r"|make\s+sure\s+(?:that\s+)?you\s+(?:get|are|['’]re|will\s+be)\s+(?:approved|accepted))\b"
             r"(?:\s*,?\s*(?:for\s+sure|no\s+problem|guaranteed|easily|no\s+matter\s+what|no\s+question))?",
             "fixed", _APPROVAL, "I changed it to \"help you apply\". " + _APPROVED_FIX,
             repl=_get_you_approved_repl, skip=_c._hedged),
    # "You qualify." on its own: a promise unless the carrier decided. Fine for Medicare and the like.
    _Pattern("BANNED_CLAIM",
             r"\byou\s+(?:definitely\s+|already\s+|totally\s+|easily\s+|absolutely\s+|now\s+)?qualify\b"
             r"(?!\s+for\s+(?:medicare|medicaid|social\s+security|part\s+[abd]\b|a\s+special|extra\s+help|(?:a|the|our)\s+(?:\w+\s+)?discount|a\s+refund))",
             "warn", "\"You qualify\" reads as a promise unless the carrier has already decided. " + _APPROVAL,
             _APPROVED_FIX, skip=_qualify_not_promise),
    # "They never deny claims", "claims are never denied", "pays out no matter what"
    _Pattern("BANNED_CLAIM",
             r"\b(?:they|we|it|the\s+(?:carrier|company|insurer|insurance\s+company)|(?:this|our|that)\s+(?:company|carrier|insurer|plan|policy))\s+"
             r"(?:never|don['’]?t\s+ever|doesn['’]?t\s+ever|won['’]?t\s+ever|will\s+never)\s+(?:den(?:y|ies)|turns?\s+down|rejects?)\s+(?:a\s+|any\s+|your\s+)?claims?\b"
             r"|\bclaims?\s+(?:are|is|get|gets)\s+never\s+(?:denied|rejected|turned\s+down)\b"
             r"|\bpays?\s+(?:out\s+)?no\s+matter\s+what\b|\b100\s*(?:%|percent)\s+of\s+claims\s+(?:are\s+|get\s+)?paid\b",
             "blocked", "This promises every claim gets paid. Claims can be denied, for example in the contestability period "
             "or when the application left something out.",
             "Take it out. Say what the policy covers and how a claim works, and mention the two-year contestability period."),
    _Pattern("BANNED_CLAIM", r"\balways\s+pays?\s+(?:out|claims?|the\s+claim)\b",
             "warn", "\"Always pays\" reads as a promise that every claim is paid.",
             "Say what the policy pays and when, including any waiting or contestability period.",
             skip=lambda m: _negated_right_before(m)),
]

# ---------------------------------------------------------------- 2. deposit insurance

_BANK_PRODUCT = re.compile(r"\b(?:bank|banks|cds?|certificates?\s+of\s+deposit|savings\s+accounts?|checking(?:\s+accounts?)?|"
                           r"money\s+market\s+accounts?|credit\s+unions?|deposits?)\b", _I)
_INS_PRODUCT = re.compile(r"\b(?:annuit\w*|polic(?:y|ies)|life\s+insurance|insurance|iuls?|cash\s+value|myga|fia|plan|coverage|"
                          r"death\s+benefit|it|it['’]s|this|that)\b", _I)


def _deposit_not_about_insurance(m: "re.Match") -> bool:
    """A negated mention ("not FDIC insured", the standard disclosure) or one about a bank product
    ("your CD is FDIC insured") is fine."""
    if _negated_right_before(m):
        return True
    before = _before(m)
    bank = [b.end() for b in _BANK_PRODUCT.finditer(before)]
    ins = [i.end() for i in _INS_PRODUCT.finditer(before)]
    return bool(bank) and (not ins or bank[-1] > ins[-1])


DEPOSIT_PATTERNS: List[_Pattern] = [
    _Pattern("BANNED_CLAIM",
             r"\b(?:fdic|sipc|ncua)[- ]?(?:insured|backed|protected|guaranteed|covered)\b"
             r"|\b(?:insured|protected|backed|covered|guaranteed)\s+by\s+(?:the\s+)?(?:fdic|sipc|ncua)\b"
             r"|\b(?:fdic|sipc|ncua)\s+(?:insures|covers|protects|backs|guarantees)\b"
             r"|\bfederally[- ](?:insured|guaranteed|backed|protected)\b"
             r"|\b(?:guaranteed|insured)\s+by\s+the\s+(?:u\.?s\.?\s+|us\s+|federal\s+|state\s+)?government\b"
             r"|\bgovernment[- ](?:guaranteed|insured)\b",
             "blocked", "This says the plan is insured or guaranteed like a bank deposit. Life insurance and annuities aren't "
             "FDIC or SIPC insured or government guaranteed: they're backed by the insurance company's claims-paying ability.",
             "Take it out. If it helps, say \"It's backed by the claims-paying ability of the insurance company, not the FDIC.\"",
             skip=_deposit_not_about_insurance),
    _Pattern("BANNED_CLAIM", r"\b(?:state\s+|life\s+and\s+health\s+)?(?:insurance\s+)?guaranty\s+(?:association|fund)s?\b",
             "warn", "Many states don't allow the guaranty association to be used to sell insurance.",
             "Leave it out of sales messages. If the client asks, point them to the state insurance department's own page.",
             sales_only=True),
]

# ---------------------------------------------------------------- 3. invested in the market

_PRODUCT_SUBJECT = re.compile(r"\b(?:cash\s+values?|iuls?|indexed\s+(?:universal\s+life|annuit\w*|life)|polic(?:y|ies)|premiums?|annuit\w*|"
                              r"myga|fia|whole\s+life|universal\s+life|life\s+insurance|death\s+benefit)\b", _I)
_VARIABLE = re.compile(r"\b(?:variable|vul|va|sub-?accounts?|separate\s+account|prospectus|401\(?k\)?|ira|brokerage)\b", _I)
_INVEST_NEG = re.compile(r"\b(?:not|isn['’]?t|aren['’]?t|never|instead\s+of|rather\s+than|unlike|outside|without|no)\b", _I)


def _not_product_in_market(m: "re.Match") -> bool:
    sentence = _sentence(m)
    if _VARIABLE.search(sentence):
        return True  # variable products really are invested in subaccounts
    before = _before(m)
    subj = list(_PRODUCT_SUBJECT.finditer(before))
    if not subj and not _PRODUCT_SUBJECT.search(m.group(0)):
        return True
    tail = before[subj[-1].end():] if subj else before
    return bool(_INVEST_NEG.search(tail) or _INVEST_NEG.search(m.group(0)))


_MARKET = (r"(?:the\s+)?(?:s\s*&\s*p(?:\s*500)?|stock\s+market|market|stocks?|equities|mutual\s+funds?|index\s+funds?|"
           r"(?:an?\s+)?(?:market\s+)?index|nasdaq|dow(?:\s+jones)?)")

MARKET_PATTERNS: List[_Pattern] = [
    _Pattern("BANNED_CLAIM",
             r"\b(?:is|are|gets?|will\s+be|goes|go|being|been)?\s*(?:directly\s+|straight\s+|right\s+)?"
             r"(?:invest(?:s|ed|ing)?|put|placed|goes|go)\s+(?:directly\s+|straight\s+|right\s+)?(?:in|into)\s+" + _MARKET + r"\b"
             r"|\b(?:is|are|sits?|stays?)\s+in\s+the\s+(?:stock\s+)?market\b",
             "blocked", "This says the money is in the market. In an IUL or indexed annuity, the cash value isn't invested in the "
             "market or an index: interest is credited based on an index, with a cap on the top and a floor on the bottom.",
             "Say it plainly, like \"Interest is linked to an index like the S&P 500, with a cap and a floor. Your money isn't in the "
             "market.\" Calling it an investment can get your license in trouble.",
             skip=_not_product_in_market),
]

# ---------------------------------------------------------------- 4. returns, pressure, urgency

_RANGE_PCT = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:%|percent)?\s*(?:to|-|–|or)\s*(\d+(?:\.\d+)?)\s*(%|percent\b)", _I)
_NOT_HEDGED_PROJECTION = re.compile(r"\b(?:illustrat\w*|project\w*|non-?guaranteed|assum\w*|could|might|may|if)\b", _I)

RETURN_PATTERNS: List[_Pattern] = [
    _Pattern("BANNED_CLAIM", r"\b(?:double|triple|quadruple)\s+(?:your|their|his|her|the)\s+(?:money|investment|savings|cash|nest\s+egg)\b",
             "blocked", "This promises a return (\"{found}\"). No one can promise how money grows.",
             "Take it out. Say the cash value can grow, and show the carrier's illustration with its disclaimers.",
             skip=_c._hedged),
    _Pattern("BANNED_CLAIM",
             r"\byou(?:['’]ll|\s+will|['’]re\s+going\s+to|\s+are\s+going\s+to|['’]d)\s+(?:have|be\s+sitting\s+on|end\s+up\s+with|retire\s+with|walk\s+away\s+with)\s+"
             r"(?:over\s+|at\s+least\s+|more\s+than\s+|about\s+|around\s+)?"
             r"(?:\$\s?\d[\d,.]*\s*(?:k|m|million|thousand)?|an?\s+(?:million|half[- ]million|quarter[- ]million)(?:\s+dollars)?|"
             r"\d[\d,.]*\s*(?:thousand|million)(?:\s+dollars)?|(?:\w+\s+)?(?:hundred\s+)?thousand\s+dollars)"
             r"(?:\s+(?:in|of)\s+(?:cash\s+value|savings|the\s+account|your\s+account|the\s+policy|growth))?\s+"
             r"(?:by\s+(?:age\s+)?\d{2}\b|at\s+(?:age\s+)?\d{2}\b|by\s+retirement|when\s+you\s+(?:retire|turn\s+\d{2})|in\s+\d+\s+years)",
             "blocked", "This promises a dollar amount in the future (\"{found}\"). No one can promise how cash value grows.",
             "Take it out, or show the carrier's illustration and call it illustrated and not guaranteed.",
             skip=lambda m: bool(_NOT_HEDGED_PROJECTION.search(_sentence(m)))),
]

_PRESSURE = "This pushes them to decide fast. Insurance decisions shouldn't be rushed, and pressure is a common complaint."
_PRESSURE_FIX = ("Take the pressure out. If there's a real date, say what it is and why, like \"The enrollment period ends "
                 "December 7.\" Otherwise, ask when works for them.")

PRESSURE_PATTERNS: List[_Pattern] = [
    # Signing without reading, and coaching a wrong answer on the application: never fine.
    _Pattern("BANNED_CLAIM",
             r"\b(?:just\s+)?sign\s+(?:it\s+|here\s+|now\s+|first\s+)?(?:and|then)\s+(?:read|look\s+(?:at|over)|review|go\s+over)\s+(?:it\s+|them\s+|(?:the|your)\s+\w+\s+)?later\b"
             r"|\b(?:no\s+need|don['’]?t\s+(?:need|bother|worry\s+about))\s+(?:to\s+)?read(?:ing)?\s+(?:it|them|the\s+(?:policy|contract|application|app|fine\s+print|paperwork|forms?))\b"
             r"|\bskip\s+(?:reading\s+)?the\s+fine\s+print\b",
             "blocked", "This tells them to sign without reading. They need to read what they sign, and they keep the right to.",
             "Take it out. Offer to walk them through it, like \"Take your time reading it, and call me with any questions.\""),
    _Pattern("BANNED_CLAIM",
             r"\b(?:just\s+)?(?:put|mark|check|say|answer|write|click)\s+(?:a\s+)?[\"“']?no[\"”']?\s+(?:on|for|to)\s+(?:that|this|the|those|these)\s+(?:\w+\s+)?(?:questions?|ones?|boxe?s?|parts?)\b"
             r"|\b(?:leave|keep)\s+(?:that|it|this|those|them|the\s+\w+)\s+off\s+(?:the|your)\s+(?:app|application|forms?)\b"
             r"|\bdon['’]?t\s+(?:mention|disclose|list|bring\s+up|tell\s+(?:them|the\s+carrier|underwriting|the\s+underwriters?|the\s+examiner)\s+about)\s+"
             r"(?:that|it|the\s+\w+|your\s+\w+|his\s+\w+|her\s+\w+)\b(?=[^.!?\n]*\b(?:app|application|carrier|underwrit\w*|exam\w*|paramed\w*|questions?|forms?)\b)",
             "blocked", "This coaches a wrong or missing answer on the application. That's misrepresentation: the carrier can "
             "deny the claim or cancel the policy, and the agent's license is at risk.",
             "Take it out. Tell them to answer every question honestly, and that you'll find the right carrier for what they share."),
    _Pattern("BANNED_CLAIM", r"\bback-?dat\w*\b",
             "warn", "Backdating a policy is the carrier's decision, and it means paying premiums back to that date.",
             "Say you'll ask the carrier whether backdating is an option and what it costs, instead of promising it.",
             skip=lambda m: _negated_right_before(m)),
    _Pattern("BANNED_CLAIM",
             r"\bwhat\s+kind\s+of\s+(?:a\s+)?(?:father|mother|parent|husband|wife|dad|mom|son|daughter|person|man|woman)\s+(?:would\s+)?leaves?\b"
             r"|\bdo\s+you\s+(?:really\s+)?want\s+(?:your\s+)?(?:\w+\s+)?(?:family|kids|wife|husband|children|spouse)\s+to\s+(?:be\s+left\s+with\s+nothing|suffer|struggle|go\s+broke|lose\s+the\s+house|pay\s+for\s+your\s+funeral)\b",
             "warn", "This uses guilt to push the sale. Pressure like that is a common complaint.",
             "Say what the coverage does for the family instead, like \"This would give your family money for the funeral and bills.\""),
    # artificial urgency: sales only (a carrier's real deadline in a service message is fine)
    _Pattern("BANNED_CLAIM",
             r"\b(?:i|we)\s+(?:really\s+)?(?:need|want|have\s+to\s+have|must\s+have|gotta\s+have)\s+(?:an?\s+|your\s+)?(?:answer|decision|yes|commitment|signature|go-?ahead)\s+"
             r"(?:from\s+you\s+)?(?:today|tonight|right\s+now|now|asap|by\s+(?:tonight|today|the\s+end\s+of\s+(?:the\s+)?day|end\s+of\s+(?:the\s+)?day|this\s+afternoon|noon)|in\s+the\s+next\s+(?:hour|few\s+hours))\b"
             r"|\byou\s+(?:need\s+to|have\s+to|must|['’]ve\s+got\s+to|gotta|should)\s+(?:decide|sign|commit|act|move|apply|buy|lock\s+(?:it|this)\s+in)\s+(?:today|tonight|right\s+now|now|fast|quickly|immediately|asap)\b"
             r"|\blet['’]?s\s+(?:move|act)\s+(?:fast|quickly)\b|\bwe\s+(?:need|have)\s+to\s+(?:move|act)\s+(?:fast|quickly)\b"
             r"|\bdon['’]?t\s+wait\b(?!\s+to\s+(?:call|text|reach|ask|let|email|contact|message|tell))"
             r"|\bwhat\s+are\s+you\s+waiting\s+for\b|\bnow\s+or\s+never\b"
             r"|\b(?:only|just)\s+(?:\d+|one|two|three|a\s+(?:few|couple(?:\s+of)?))\s+(?:policies|plans|of\s+these\s+plans)\s+(?:left|remaining)\b"
             r"|\b(?:this|the|my)\s+(?:offer|deal|price|rate|quote)\s+(?:won['’]?t|will\s+not|doesn['’]?t)\s+last\b"
             r"|\b(?:decide|sign)\s+(?:today|tonight|right\s+now)\s+or\b",
             "warn", _PRESSURE, _PRESSURE_FIX, sales_only=True),
]

# ---------------------------------------------------------------- 5. health details

_EXTRA_HEALTH_TERMS = [
    r"hospice", r"palliative\s+care", r"end[- ]stage\s+\w+",
    r"(?:is|['’]s|was|are|['’]re|been|being|he|she|they)\s+(?:now\s+|still\s+)?terminally\s+ill",
    r"(?:is|['’]s|was|are|['’]re)\s+(?:now\s+)?terminal\b(?!\s+(?:illness\s+)?(?:riders?|benefits?|provisions?))",
    r"blood\s+thinners?", r"pacemakers?", r"defibrillators?", r"c-?pap", r"hysterectomy", r"mastectomy", r"lumpectomy", r"biops(?:y|ies)",
    r"mammograms?", r"colonoscop(?:y|ies)", r"in\s+remission", r"remission", r"(?:knee|hip|joint)\s+replacements?", r"arthritis",
    r"adhd", r"autism", r"thyroid", r"migraines?", r"miscarr(?:ied|y|ying)", r"ivf", r"in\s+vitro", r"fertility\s+treatments?",
    r"memory\s+(?:loss|problems?|issues?)", r"(?:his|her|their|your)\s+mental\s+health", r"(?:his|her|their|your)\s+anxiety",
    r"(?:is|['’]s|was|feels?|feeling|been)\s+depressed", r"(?:is|['’]s|was|being)\s+(?:obese|overweight)",
    r"(?:weighs?|weighed|weighing|lost|gained|is|['’]s)\s+(?:about\s+|over\s+|almost\s+|nearly\s+)?\d{2,3}\s*(?:pounds|lbs?)\b",
    r"(?:his|her|their|your|my)\s+(?:blood\s+)?sugar\b", r"(?:blood\s+)?sugar\s+(?:is|was|runs?|ran|levels?)\s+(?:high|low|up|\d)",
    r"marijuana", r"cannabis", r"nicotine", r"on\s+disability\b(?!\s+insurance)", r"er\s+visits?", r"emergency\s+room", r"in\s+the\s+hospital",
    r"tested\s+positive", r"(?:had|has|have|got)\s+covid", r"long\s+covid", r"(?:a|new)\s+kidney", r"hearing\s+aids?", r"wheelchair",
    r"cardiologist", r"oncologist", r"neurologist", r"psychiatrist", r"therapist\s+for", r"seizure", r"heart\s+murmur", r"aneurysm",
    r"(?:she|she['’]s|she\s+is|wife\s+is|wife['’]s|daughter\s+is|daughter['’]s|they['’]re|they\s+are|you['’]re|you\s+are)\s+expecting\b"
    r"(?!\s+(?:a|an|the|your|my|his|her|our|their|to|it|that|this|them|him|us|me|you|some|any|more|less|news|results?|calls?|word|payment|check)\b)",
    r"expecting\s+(?:a\s+baby|twins|(?:her|their|our)\s+first|a\s+(?:boy|girl))",
    # Spanish
    r"embarazada", r"diab[eé]tic[oa]", r"infarto", r"c[aá]ncer", r"presi[oó]n\s+alta", r"az[uú]car\s+alta", r"pastillas\s+para\s+(?:la\s+)?\w+",
    r"(?:su|tu)\s+medicamentos?", r"quimioterapia", r"di[aá]lisis", r"insulina", r"derrame\s+cerebral", r"(?:est[aá]|tiene)\s+(?:enferm[oa]|deprimid[oa])",
]
_EXTRA_HEALTH_RE = re.compile(r"\b(?:" + "|".join(_EXTRA_HEALTH_TERMS) + r")", _I)
# Case matters here: "MS" the condition, never "Ms." the title or "MS Teams"; "AA" the meeting.
_EXTRA_HEALTH_CASED = re.compile(
    r"\b(?:has|had|have|with|her|his|their|your|of|for|from|for\s+her|for\s+his)\s+MS\b(?!\.?\s*(?:Teams|Word|Excel|Office|Outlook|Access|degree|in\b))"
    r"|\b(?:goes|go|going|went|attends?|attending)\s+to\s+(?:AA|NA)\b")
_PERSON_WORDS = re.compile(r"\b(?:he|she|his|her|him|he['’]s|she['’]s)\b", _I)


def _health_hit(text: str) -> Optional["re.Match"]:
    hits = [m for rx in (_EXTRA_HEALTH_RE, _EXTRA_HEALTH_CASED) for m in [rx.search(text or "")] if m]
    return min(hits, key=lambda m: m.start()) if hits else None


def _health_hits(text: str) -> List[str]:
    found = [m.group(0).strip().lower() for m in _EXTRA_HEALTH_RE.finditer(text or "")]
    found += [m.group(0).strip() for m in _EXTRA_HEALTH_CASED.finditer(text or "")]
    return list(dict.fromkeys(found))


def scan_health_extra(text: str, channel: str, names=None, story_ok: bool = False) -> List[dict]:
    """Health wording content.scan_health doesn't know, under the same channel rules: blocked in a message to one
    person (a call script warns); on a post, ad, page or form blocked when it's about a named or pointed-to person,
    or a client story without written permission (a warn with it). General health talk with no person passes."""
    hits = _health_hits(text)
    if not hits:
        return []
    shown = ", ".join(hits[:3])
    if channel in _c.ONE_TO_ONE:
        if channel == "call":
            return [_c._finding("SENSITIVE_DATA", "warn",
                                "This call script mentions health details (" + shown + "). Fine to talk about live with the client, "
                                "never on a voicemail or with anyone else on the line.",
                                "Confirm you're talking to the client before you bring it up.")]
        return [_c._finding(
            "SENSITIVE_DATA", "blocked",
            "This has health details (" + shown + "). Health details can't go in " + _c._a(_c._channel_word(channel)) + ", even to the client.",
            "Take the health part out and ask for a quick call instead, for example: \"I have an update for you. When's a good time to talk?\"",
            found=hits[0])]
    named = _c.named_people(text, names)
    m = _health_hit(text)
    about_one = bool(m and _PERSON_WORDS.search(_sentence(m)))
    story = bool(_c._CLIENT_STORY.search(text))
    if not (named or about_one or story):
        return []
    if named:
        return [_c._finding(
            "SENSITIVE_DATA", "blocked",
            "This names someone (" + ", ".join(named[:2]) + ") and shares health details (" + shown + "). Health details about a real "
            "person can't go in " + _c._a(_c._channel_word(channel)) + ", even with their okay.",
            "Take the health details out. If it's a client story, leave out their name and anything else that points to them.",
            found=named[0])]
    if story_ok:
        return [_c._finding("SENSITIVE_DATA", "warn", "This shares one person's health details (" + shown + ").",
                            "You said you have their written permission. Still leave out names, faces and health details where you can.")]
    return [_c._finding(
        "SENSITIVE_DATA", "blocked",
        "This shares one person's health details (" + shown + "). Telling someone's health story publicly needs their written permission first.",
        "Take the health details out. Or, if they gave you written permission to share their story, tell me and check it again.",
        found=hits[0])]


# ---------------------------------------------------------------- 6. private numbers

_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_FULL_DATE = (r"(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|" + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{2,4}|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH
              + r",?\s+\d{2,4}|\d{4}-\d{2}-\d{2}|the\s+[a-z]+(?:[- ][a-z]+)?\s+of\s+" + _MONTH + r"(?:,?\s*[a-z]+(?:[- ][a-z]+)?|,?\s*\d{2,4})?)")

_REDACT_PATTERNS = [
    ("a PIN or security code",
     re.compile(r"\b(?:pin|pin\s+number|passcode|pass\s+code|security\s+code|access\s+code|cvv2?|cvc|verification\s+code|one[- ]time\s+code)"
                r"\s*(?:#|no\.?)?\s*(?:is|was|:|=|-)?\s*(?P<val>\d(?:[\s-]?\d){2,7})\b", _I)),
    ("the last four of an SSN",
     re.compile(r"\b(?:last\s+(?:4|four)(?:\s+digits)?\s+of\s+(?:(?:his|her|their|your|my|the)\s+)?(?:ssn|ss\s*#|social(?:\s+security)?(?:\s+(?:number|no\.?|#))?)"
                r"|(?:ssn|ss\s*#|social(?:\s+security)?(?:\s+(?:number|no\.?|#))?)\s+(?:ending|ends|ended)(?:\s+(?:in|with))?"
                r"|(?:ssn|social)\s+last\s+(?:4|four))\s*(?:is|are|was|:|-|=)?\s*(?P<val>\d{4})\b", _I)),
    ("a date of birth",
     re.compile(r"\b(?:dob|d\.o\.b\.?|date\s+of\s+birth|birth\s*date|fecha\s+de\s+nacimiento)\s*(?:is|was|:|-|=|of)?\s*(?P<val>" + _FULL_DATE + r")", _I)),
    ("a date of birth",
     re.compile(r"\bborn\s+(?:on\s+)?(?P<val>" + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH + r",?\s+\d{4})", _I)),
]

_WARN_NUMBERS = [
    ("a card or account ending",
     re.compile(r"\b(?:card|visa|mastercard|amex|discover|debit|credit|account|acct|checking|savings|routing|bank)\b[^.!?\n]{0,15}?"
                r"\b(?:ending|ends|ended)(?:\s+(?:in|with))?\s*(?:#\s*)?(?P<val>\d{2,4})\b"
                r"|\blast\s+(?:4|four)(?:\s+digits)?(?:\s+(?:of|on)\s+(?:the|your|his|her|their)\s+(?:card|account|routing(?:\s+number)?|checking))?\s*(?:is|are|:|-)?\s*(?P<v2>\d{4})\b", _I)),
    ("a birth month and year",
     re.compile(r"\bborn\s+(?:in\s+)?(?P<val>" + _MONTH + r",?\s+(?:of\s+)?\d{4})\b", _I)),
    ("someone else's birthday",
     re.compile(r"\b(?:his|her|their)\s+(?:birthday|cumplea[nñ]os)\s+(?:is|was|falls\s+on)\s+(?:on\s+)?(?P<val>\d{1,2}/\d{1,2}(?:/\d{2,4})?|" + _MONTH + r"\s+\d{1,2}(?:st|nd|rd|th)?)", _I)),
]


def scan_numbers(text: str, channel: str) -> Tuple[str, List[dict]]:
    """PINs, SSN last four and dates of birth come out (fixed). Card or account endings, a birth month and year, and a
    third person's birthday are a warn. A call script is left alone (the agent may need them to verify the caller)."""
    if not text or channel == "call":
        return text, []
    out, kinds = text, []
    for kind, rx in _REDACT_PATTERNS:
        def _sub(m, kind=kind):
            kinds.append(kind)
            return m.string[m.start():m.start("val")] + REDACTED
        out = rx.sub(_sub, out)
    findings: List[dict] = []
    if kinds:
        findings.append(_c._finding(
            "SENSITIVE_DATA", "fixed",
            "I took out " + _c._join(sorted(set(kinds))) + ". That can't go in " + _c._a(_c._channel_word(channel)) + ", even to the client.",
            "If they need it, go over it on a call or point them to the carrier's portal."))
    warned = [(kind, m) for kind, rx in _WARN_NUMBERS for m in [rx.search(out)] if m]
    if warned:
        kind, m = warned[0]
        findings.append(_c._finding(
            "SENSITIVE_DATA", "warn",
            "This has " + _c._join(sorted({k for k, _ in warned})) + " (\"" + m.group(0).strip() + "\"). Partial numbers and birth dates "
            "are private and help someone pretend to be the client.",
            "Leave the digits out, like \"the card on file\" or \"your payment method\". Go over details like that on a call.",
            found=m.group(0).strip()))
    return out, findings


# ---------------------------------------------------------------- the pass


def _is_sales(text: str, purpose: str) -> bool:
    p = (purpose or "").strip().lower()
    if p in ("service", "reminder", "education"):
        return bool(_c.reads_as_sales(text))
    return True


def _range_promise(text: str) -> Tuple[Optional["re.Match"], List[dict]]:
    """ "You'll get 6 to 8 percent a year": read the range as its top number and ask content.scan_promises."""
    for m in _RANGE_PCT.finditer(text or ""):
        single = text[:m.start()] + m.group(2) + " " + m.group(3) + text[m.end():]
        if any(f["severity"] == "blocked" for f in _c.scan_promises(single)):
            found = m.group(0)
            return m, [_c._finding(
                "BANNED_CLAIM", "blocked",
                "This promises a return (\"" + found + "\"). No one can promise a return, and a range of percentages reads as one.",
                "Take the numbers out. Say the cash value can grow, and show the carrier's illustration, which calls it an "
                "illustrated rate, not a promise.", found=found)]
    return None, []


def scan(text: str, channel: str, purpose: str, names=None, story_ok: bool = False,
         prior: Optional[List[dict]] = None) -> Tuple[str, List[dict]]:
    """The second pass on text content.check_text has already worked on. Returns (text, new findings).

    prior: the findings so far, so a health detail content.scan_health already blocked isn't reported twice.
    A "fixed" finding changes the words; a "blocked" one drops the clause that carries it as a suggestion only."""
    if not text:
        return text or "", []
    prior = prior or []
    findings: List[dict] = []
    out = text

    out, f = scan_numbers(out, channel)
    findings += f

    if not any(p.get("code") == "SENSITIVE_DATA" and p.get("severity") in ("blocked", "warn") and "health" in p.get("message", "")
               for p in prior):
        health = scan_health_extra(out, channel, names=names, story_ok=story_ok)
        findings += health
        if any(h["severity"] == "blocked" for h in health) and channel in _c.ONE_TO_ONE and channel != "call":
            out = _c.drop_matches(out, _health_hit)  # a suggestion only: the result stays blocked

    sales = _is_sales(text, purpose)
    patterns = APPROVAL_PATTERNS + DEPOSIT_PATTERNS + MARKET_PATTERNS + RETURN_PATTERNS + PRESSURE_PATTERNS
    for p in patterns:
        if p.sales_only and not sales:
            continue
        m = p.first(out)
        if m is None:
            continue
        found = m.group(0).strip()
        message = p.message.replace("{found}", found)
        if p.repl is not None:
            def _sub(mm, p=p):
                if p.skip and p.skip(mm):
                    return mm.group(0)
                return p.repl(mm) if callable(p.repl) else p.repl
            out = p.re.sub(_sub, out)
            findings.append(_c._finding(p.code, "fixed", message, p.fix, found=found))
            continue
        findings.append(_c._finding(p.code, p.severity, message, p.fix, found=found))
        if p.severity == "blocked":
            out = _c.drop_matches(out, p.first)  # a suggestion only: the result stays blocked

    if not any(f["code"] == "BANNED_CLAIM" and f["severity"] == "blocked" and "return" in f["message"] for f in prior):
        m, f = _range_promise(out)
        if f:
            findings += f
            out = _c.drop_matches(out, lambda t: _RANGE_PCT.search(t))
    return out, findings
