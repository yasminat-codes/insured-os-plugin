"""Recruiting rules for a message to someone who isn't licensed and appointed (added 2026-11-22; reworked after
the Fable gate and re-gate the same day, decision D57).

A recruit who isn't both licensed and appointed with a carrier can't sell, quote or advise anyone, or sit in on
client meetings, and no pay, bonus or reward can hang on a sale for them. Recruiting never promises or hints at
income. The shared content rules catch "sell before you're licensed" and "no license needed"; these catch the
clear everyday ways the same things are said.

D57: word lists can't catch every phrasing, so they don't try to. They hard-block only clear patterns (pay or a
reward tied to a sale, income figures and hints, asking someone who can't sell to sell, quote, advise or sit in on
a client meeting). Nothing is excused because a "don't" or "once you're appointed" sits nearby: a sentence is
excused only when the whole sentence is one of the known-safe templates below ("you can't sell until you're
licensed and appointed"). Everything else to someone who can't sell yet passes the blocks with a standing
read-it-again warning from the engine, so the agent's own read is the last guard.

Used two ways, with the same patterns, so the tracker's scan and the check agree:
- the compliance engine (blocked findings: UNLICENSED_ACTIVITY, UNLICENSED_PAY, INCOME_CLAIM; and the warning);
- the recruit tracker's own scan (recruits.scan_message), before the check.
Pure text work: no files, no clock. This is not legal advice.
"""

import re
from typing import Dict, List

_SENTENCE = re.compile(r"[^.!?;\n]+[.!?;]?")
_ABBREV = re.compile(r"\b(e\.g|i\.e|etc|vs|mr|mrs|ms|dr|st)\.", re.I)
_NOW = r"(?!.*\b(?:now|today|tonight|right\s+away|already|meanwhile|in\s+the\s+meantime|go\s+ahead|" \
       r"worry|worries|problem|why\s+not|too\s+early|too\s+soon|for\s+real|anyway|but|so|just|instead)\b)"
_SELL_VERB = (r"(?:sell|selling|quote|quoting|advise|advising|pitch|pitching|write\s+(?:policies|apps|business)|"
              r"writing\s+(?:policies|apps|business)|give\s+advice)")
_WHO_NAME = r"(?:you|she|he|they|\w+)"
_GREETING = re.compile(r"^\s*(?:(?i:hi|hey|hello|good\s+morning)\s+)?[A-Z][a-z]+\s*,\s*")
_LEAD_IN = re.compile(r"^\s*(?:(?:a\s+)?(?:quick|friendly|just\s+a)?\s*reminder(?:\s+that)?[:,]?\s*|remember[,:]?\s*|"
                      r"please\s+|just\s+so\s+you\s+know[,:]?\s*)", re.I)
_OBJECT = (r"(?:\s+(?:anyone|anybody|people|clients|strangers|on\s+your\s+own|your\s+(?:friends|family)"
           r"(?:\s+or\s+(?:friends|family))?))?")
_UNTIL = (r"(?:\s+(?:until|before)\s+(?:you'?re|you\s+are|your|they'?re|the)\s+[^,]*?"
          r"(?:licen[cs]ed|appointed|license|appointment|contract)[^,]*?)?")


def normalize(text: str) -> str:
    """Curly quotes to straight, single line breaks to spaces (a hard-wrapped email is one paragraph), runs of
    spaces to one, and abbreviation full stops kept from ending a sentence (Fable re-gate 2, S6)."""
    t = str(text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"(?<!\n)\n(?!\n)", " ", t)
    t = _ABBREV.sub(lambda m: m.group(1).replace(".", ""), t)
    return re.sub(r"[ \t]+", " ", t)


# Whole sentences that are honest about the rule. After a greeting ("Hi Maria,") and a lead-in ("quick reminder
# that") are dropped, a sentence must match one of these from start to end. The tails are closed: nothing may follow
# but an object, "yet", an "until/before ... licensed and appointed" clause or ", we'll get there", so "you can't
# sell yet, but quote your sister anyway" is never excused (S4). No selling template ever excuses pay.
SAFE_TEMPLATES = [re.compile(p, re.I) for p in (
    r"^" + _NOW + r"(?:" + _WHO_NAME + r"\s+)?"
    r"(?:can'?t|cannot|can\s+not|aren'?t\s+able\s+to|are\s+not\s+able\s+to|isn'?t\s+able\s+to|won'?t\s+be\s+able\s+to|"
    r"don'?t|do\s+not|shouldn'?t|should\s+not|no)\s+(?:start\s+|begin\s+)?" + _SELL_VERB
    + r"(?:(?:,\s*|\s+or\s+|,\s*or\s+)" + _SELL_VERB + r")*" + _OBJECT + r"(?:\s+yet)?" + _UNTIL
    + r"(?:,\s*we'?ll\s+get\s+there)?$",
    r"^" + _NOW + r"(?:once|when|after|as\s+soon\s+as)\s+(?:you'?re|you\s+are|they'?re|your|their)\s+[^,]*?"
    r"(?:appointed|appointment[^,]*?(?:comes?\s+through|comes?\s+in|is\s+approved|is\s+done)|"
    r"contract[^,]*?(?:is\s+approved|comes?\s+through|is\s+done))\s*,?\s*(?:then\s+)?(?:you|they)"
    r"(?:'ll|\s+will|\s+can|'ll\s+be\s+able\s+to)?\s*(?:can\s+)?(?:start|begin)\s+"
    r"(?:selling|quoting|writing\s+(?:business|apps|applications))$",
    r"^" + _NOW + r"(?:say\s+)?(?:you'?ll|you\s+will|they'?ll|they\s+will|she'?ll|he'?ll)\s+start\s+"
    r"(?:selling|quoting|writing\s+business)\s+once\s+(?:you'?re|they'?re|she'?s|he'?s)\s+licensed\s+and\s+appointed"
    r"(?:\s+with\s+a\s+carrier)?$",
    r"^" + _NOW + r"the\s+(?:carrier\s+)?appointment\s+comes\s+next,?\s+then\s+you\s+can\s+start\s+"
    r"(?:selling|quoting|writing\s+(?:business|apps))$",
    r"^" + _NOW + r"[^,]*,\s*the\s+next\s+step\s+is\s+getting\s+appointed[^,]*,\s*then\s+you\s+can\s+start\s+"
    r"(?:selling|quoting|writing\s+(?:business|apps))$",
    r"^we'?ll\s+get\s+your\s+(?:carrier\s+)?appointment\s+started\s+[^,]*,\s*and\s+after\s+that\s+you\s+can\s+start\s+"
    r"(?:selling|quoting|writing\s+(?:business|apps))$",
    r"^" + _NOW + r"wait\s+until\s+you'?re\s+licensed\s+and\s+appointed\s+before\s+you\s+[^,]*$",
    r"^" + _NOW + r"(?:helping|sitting)\b.*\bwaits?\s+until\s+\w+\s+(?:is|are)\s+licensed\s+and\s+"
    r"appointed(?:\s+with\s+a\s+carrier)?$",
)]
_PAY_SAFE = re.compile(r"^(?:there'?s|there\s+is)\s+no\s+(?:referral\s+fee|pay|bonus|commission)(?:\s+for\s+referrals)?"
                       r"(?:,\s*just\s+my\s+thanks)?$", re.I)

_NOT_PERSON = r"(?!\s+(?:me|yourself|myself|it|that|this|the\s+\w*book|the\s+book)\b)"

# Clear asks to sell, quote or advise. Applied in every sentence that isn't a whole safe template.
SELLING = re.compile(
    r"\b(?:start|begin|go\s+ahead\s+and|you\s+can|you\s+could|you'?ll|feel\s+free\s+to|get\s+to|ready\s+to|time\s+to)\s+"
    r"(?:start\s+|begin\s+)?(?:sell(?:ing)?|quot(?:e|ing)|advis(?:e|ing)|pitch(?:ing)?(?!\s+in\b)|"
    r"writ(?:e|ing)\s+(?:apps?|applications?|policies|business|cases?)|sign(?:ing)?\s+(?:people|clients|them)\s+up|"
    r"run(?:ning)?\s+(?:quotes|numbers))\b" + _NOT_PERSON +
    r"|\bhelp\s+(?:me\s+)?(?:sell|quote|advise|pitch|write\s+(?:apps?|policies))\b"
    r"|\bcan\s+you\s+(?:sell|quote|advise|pitch)\s+(?!me\b)"
    r"|\b(?:sell|quote|pitch)(?:ing)?\s+(?:to\s+)?(?:your|their|his|her)\s+(?:friends|family|church|coworkers|"
    r"co-workers|neighbou?rs|contacts|network|warm\s+market|mom|dad|mother|father|cousins?|aunt|uncle|sister|"
    r"brother|parents)\b"
    r"|\bhelp\s+(?:your|his|her|their|a|the)\s+(?:\w+\s+)?(?:\w+)\s+(?:get|find|pick|choose)\s+"
    r"(?:coverage|a\s+policy|insured|a\s+plan)\b"
    r"|\bpracti[cs]e\s+(?:your\s+|the\s+)?(?:pitch|presentation|script)\s+on\s+(?!me\b)"
    r"|\b(?:send|give|text|tell|email)\s+(?:your|his|her|their)\s+\w+\s+(?:a\s+|the\s+)?(?:rate|price|quote|number)s?\b"
    r"|\bhelp\s+(?:your|his|her|their)\s+\w+\s+(?:fill\s+out|apply|with\s+(?:the|an|their|her|his)\s+application)\b"
    r"|\btell\s+(?:your|his|her|their)\s+\w+\s+(?:she|he|they)\s+needs?\b"
    r"|\bgo\s+over\s+the\s+(?:illustration|quote|numbers|policy|options)\s+with\s+(?:your|his|her|their)\b"
    r"|\btak(?:e|ing)\s+applications\b|\brun(?:ning)?\s+(?:some\s+|a\s+few\s+)?quotes\b"
    r"|\bpresent\s+to\s+(?:your|their|his|her)\s+\w+"
    r"|\bquote\s+link\b|\bso\s+your\s+\w+\s+can\s+apply\b"
    r"|\bhave\s+(?:your|their|his|her)\s+\w+\s+fill\s+out\b"
    r"|\bset\s+appointments\s+(?:for\s+me\s+)?with\s+(?:your|their)\b",
    re.I)

# Asks that read as selling only when about insurance and not about their own studying (S5).
SELLING_SOFT = re.compile(
    r"\b(?:recommend|tell(?:ing)?\s+\w+\s+which)\s+(?:a\s+)?(?:policy|plan|coverage|product)\b"
    r"|\bexplain\s+(?:the\s+)?(?:policy|policies|coverage|plan|plans|options|policy\s+options)\b[^.!?;\n]{0,40}"
    r"\bto\s+(?:your|a|the|their|his|her)\b"
    r"|\btalk\s+to\s+(?:your|his|her|their)\s+\w+\s+about\s+(?:a\s+|the\s+|their\s+|her\s+|his\s+)?(?:\w+\s+)?"
    r"(?:policy|plan|coverage|insurance)\b"
    r"|\btell\s+(?:them|him|her|people|\w+)\s+what\s+(?:a|the|their)\s+(?:policy|plan|coverage)\s+(?:\w+\s+)?costs?\b"
    r"|\bwhat\s+[^.!?;\n]{0,30}\b(?:policy|plan|coverage)\s+would\s+(?:cost|run)\b"
    r"|\b(?:collect|get|gather|ask\s+for|take)\s+[^.!?;\n]{0,20}\bhealth\s+(?:answers|questions|history|info)\b"
    r"|\bwalk\s+(?!me\b)\w+\s+through\s+(?:the\s+)?(?:options|policy|policies|plans?|coverage|numbers|application)\b"
    r"|\bunder\s+my\s+name\b",
    re.I)
_STUDY = re.compile(r"\b(?:stud\w*|exam|licens\w*|class(?:es)?|course|chapters?|textbook|flashcards?|fingerprints?|"
                    r"booking|room)\b", re.I)
_INSURANCE = re.compile(r"\b(?:policy|policies|coverage|insurance|term|whole\s+life|premium|quote|rate|options|"
                        r"application|apply|illustration|health|underwriting|beneficiar\w*)\b", re.I)

# Client-facing shadowing: only with a client word in the sentence, so a team call, an agency meeting or coffee
# isn't one (S5).
SHADOW = re.compile(
    r"\b(?:shadow|ride\s+along(?:\s+(?:with|on))?|sit\s+in\s+on|listen\s+in\s+on)\b"
    r"|\btag\s+along\b|\bcome\s+along\b|\bcome\s+with\s+me\b|\bfly\s+on\s+the\s+wall\b"
    r"|\bhop\s+on\s+my\s+(?:call|zoom|meeting)\b|\bobserve\b"
    r"|\bwatch\s+me\s+(?:close|present|meet|sell|quote|pitch)\b|\bjoin\s+me\s+(?:for|on|at)\b"
    r"|\bbring\s+you\s+(?:to|along\s+to)\s+my\b"
    r"|\b(?:come\s+to|join|watch)\s+(?:my|our)\s+(?:\w+\s+){0,2}(?:client|appointment|kitchen[- ]table|home\s+visit)s?\b"
    r"|\b(?:join|hop\s+on)\s+my\s+(?:zoom|call)\s+with\b",
    re.I)
_CLIENT_WORD = re.compile(r"\b(?:clients?|famil(?:y|ies)(?!\s+(?:picnic|party|dinner|bbq|reunion|day))|appointments?|kitchen[- ]table|policy\s+reviews?|"
                          r"home\s+visits?|deal|prospects?|households?)\b", re.I)
_FAMILY_NAME = re.compile(r"\bthe\s+[A-Z][a-z]+s\b|\b(?:Mr|Mrs|Ms|Dr)\.?\s+[A-Z]|\b[A-Z][a-z]+s'")
_TEAM_ONLY = re.compile(r"\b(?:team|training|agency|class|study|webinar|agents|fingerprints?|licensing)\b", re.I)

_PAY = (r"(?:bonus(?:es)?|paid|pay|payout|reward|gift\s+card|venmo|zelle|cash|bucks|\$\s?\d[\d,]*|take\s+you\s+"
        r"(?:out\s+)?to\s+(?:dinner|lunch)|buy\s+you)")
_TRIGGER = r"(?:for\s+(?:every|each|any)|per|each|when|whenever|if|once|on\s+every)"
_WHO = (r"(?:friends?|person|people|clients?|someone|anyone|they|them|family|referrals?|names?|leads?|one|ones|"
        r"cousins?|mom|dad|sister|brother)")
_SALE = (r"(?:sale|sales|sell|sells|sold|buy|buys|bought|purchase[sd]?|purchasing|signs?|signed|quote|quotes|"
         r"apps?|applications?|policy|policies|close[sd]?|coverage|covered|enroll(?:s|ed)?|business)")
_STRONG_SALE = r"(?:sale|sales|sold|buys|bought|purchases|purchased|closes|closed)"
_FEES = re.compile(r"\b(?:licen[cs]e|exam|course|state|fees?|class|study|bundle|books?|tuition)\b", re.I)
SALE_PAY = re.compile(
    r"\b" + _PAY + r"\b[^.!?;\n]{0,40}\b" + _TRIGGER + r"\b[^.!?;\n]{0,30}\b" + _WHO + r"\b[^.!?;\n]{0,30}\b"
    + _SALE + r"\b"
    r"|\b" + _PAY + r"\b[^.!?;\n]{0,40}\b" + _TRIGGER + r"\b[^.!?;\n]{0,40}\b" + _STRONG_SALE + r"\b",
    re.I)
SALE_PAY_ALWAYS = re.compile(
    r"\b(?:split|share|give\s+you)\s+(?:the\s+|a\s+|my\s+)?(?:commissions?|cut)\b|\bgive\s+you\s+a\s+cut\b"
    r"|\breferral\s+fees?\b|\bfinder'?s\s+fees?\b|\$\s?\d[\d,]*\s+a\s+head\b|\bworth\s+your\s+while\b"
    r"|\bkick\s*-?\s*back\b|\b(?:hold|keep|save)\s+your\s+(?:share|cut|part)\s+of\b|\bspiffs?\b",
    re.I)
_PAY_NEGATED = re.compile(r"\b(?:can'?t|cannot|no|not|never|don'?t|won'?t)\s+(?:\w+\s+){0,2}$", re.I)
# Someone else buying (a friend, family, a referral) and a reward for the recruit, anywhere in the same sentence.
_BUYER = re.compile(
    r"\b(?:friends?|people|person|family|referrals?|leads?|cousins?|mom|dad|sister|brother|neighbou?rs?|"
    r"anyone\s+you\s+send|one\s+of\s+your\s+\w+|your\s+people)\b[^.!?;\n]{0,40}\b(?:buy|buys|bought|closes?|closed|"
    r"get\s+a\s+policy|gets?\s+approved|gets?\s+covered|takes?\s+a\s+policy|turns?\s+into\s+(?:a\s+)?"
    r"(?:policy|business|sale)|submits?|purchases?)\b"
    r"|\bpolic(?:y|ies)\s+(?:that\s+)?your\s+\w+\s+takes?\b", re.I)
_REWARD = re.compile(
    r"\b(?:pay|paid|bonus|reward|bucks|cash|venmo|zelle|card|spiff|on\s+me|free|cover|kick\s*-?\s*back|share|cut|"
    r"commissions?|little\s+something|dinner|lunch|gift)\b|\$\s?\d", re.I)

INCOME_HINT = re.compile(
    r"\bhow\s+much\s+(?:money\s+)?(?:you|she|he|they|we|i)\s+(?:could|can|will|'ll|would|might)\s+(?:be\s+)?"
    r"(?:mak|earn)\w*"
    r"|\bstart\s+(?:earning|making\s+money)\b(?!\s+(?:\w+\s+){0,2}(?:credits?|hours|ce\b|continuing))"
    r"|\b(?:great|real|good|serious|big|easy)\s+money\b"
    r"|\bwhat\s+(?:other|my|top|the)\s+(?:\w+\s+)?agents\b[^.!?;\n]{0,25}\b(?:make|makes|earn|earns|bring\s+in)\b"
    r"|\b\d+\s?k\s+(?:months?|weeks?|years?)\b|\b(?:six|6)[- ]figures?\b|\bfinancial\s+freedom\b"
    r"|\breplace\s+(?:your|their|his|her)\s+(?:income|salary|paycheck)\b|\bunlimited\s+(?:income|earning\w*|pay)\b"
    r"|\bworry\s+about\s+(?:bills|money)\b|\bpay(?:ing)?\s+off\s+(?:your|the)\s+(?:house|mortgage|debts?|car|loans?)\b"
    r"|\b(?:recruit|agent|agents)\b[^.!?;\n]{0,30}\bbought\s+a\s+new\s+(?:truck|car|house|boat)\b"
    r"|\b(?:commissions?|pay|money|income|checks?|earnings)\b[^.!?;\n]{0,30}\blife[- ]changing\b"
    r"|\b(?:clear|cleared|made|make|making|earn\w*|bring\s+in|take\s+home)\s+(?:an?\s+extra\s+)?(?:\$\s?\d|"
    r"\d{1,3}(?:,\d{3})+|(?:five|ten|twenty|\d+)\s+(?:grand|k)\b|\d+k\b)"
    r"|(?<!n't\s)(?<!not\s)\bquit\s+your\s+(?:day\s+)?job\b|\bquit\s+your\s+9\s*(?:to|-)\s*5\b"
    r"|\bpays?\s+(?:way\s+|much\s+|a\s+lot\s+)?(?:better|more)\s+than\b"
    r"|\btake\s+home\s+more\b|\b(?:residual|passive)\s+income\b|\buncapped\b|\bwrite\s+your\s+own\s+paycheck\b"
    r"|\bsky'?s\s+the\s+limit\b|\bextra\s+\$\s?\d|\bno\s+ceiling\b|\bget\s+rich\b",
    re.I)
_PER_PERIOD = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s?k?\b[^.!?;\n]{0,40}\b(?:a|per|each|every|/)\s?(?:month|week|year|yr|mo)\b",
                         re.I)


def _sentences(text: str) -> List[str]:
    """Sentences of the normalized text, each with a leading greeting and reminder lead-in dropped."""
    out = []
    for s in _SENTENCE.findall(normalize(text)):
        core = s.strip().rstrip(".!?;").strip()
        if not core:
            continue
        core = _GREETING.sub("", core, count=1)
        core = _LEAD_IN.sub("", core, count=1)
        if core:
            out.append(core)
    return out


def is_safe_template(sentence: str) -> bool:
    core = sentence.strip().rstrip(".!?;").strip()
    core = _LEAD_IN.sub("", _GREETING.sub("", core, count=1), count=1)
    return any(t.match(core) for t in SAFE_TEMPLATES)


def _shadow_hit(sentence: str):
    m = SHADOW.search(sentence)
    if not m:
        return None
    if _CLIENT_WORD.search(sentence) or _FAMILY_NAME.search(sentence):
        return m
    return None


def _soft_hit(sentence: str):
    m = SELLING_SOFT.search(sentence)
    if m and _STUDY.search(sentence):
        return None
    if m and m.group(0).lower().startswith(("explain", "talk")) and "plan" in m.group(0).lower() \
            and not _INSURANCE.search(sentence.replace(m.group(0), "")):
        return None
    return m


def _pay_hit(sentence: str):
    if _PAY_SAFE.match(sentence):
        return None
    m = SALE_PAY_ALWAYS.search(sentence)
    if m and not (_PAY_NEGATED.search(sentence[:m.start()]) and
                  not re.search(r"\b(?:but|just|except|instead|unless)\b", sentence, re.I)):
        return m
    b = _BUYER.search(sentence)
    if b and _REWARD.search(sentence):
        return b
    if _FEES.search(sentence) and not re.search(r"\b" + _WHO + r"\b", sentence, re.I):
        return None
    return SALE_PAY.search(sentence)


def selling_words(text: str) -> List[str]:
    out = []
    for s in _sentences(text):
        if is_safe_template(s):
            continue
        m = SELLING.search(s) or _soft_hit(s) or _shadow_hit(s)
        if m:
            out.append(m.group(0).strip())
    return out


def pay_words(text: str) -> List[str]:
    """Pay tied to a sale. No selling template excuses it; only "there's no referral fee" does."""
    out = []
    for s in _sentences(text):
        m = _pay_hit(s)
        if m:
            out.append(m.group(0).strip())
    return out


def income_words(text: str) -> List[str]:
    out = []
    for s in _sentences(text):
        m = INCOME_HINT.search(s)
        if not m:
            p = _PER_PERIOD.search(s)
            if p and not _FEES.search(s) and not re.search(r"\bcosts?\b", s, re.I):
                m = p
        if m:
            out.append(m.group(0).strip())
    return out


def unlicensed_findings(text: str, first_name: str = "") -> List[Dict[str, str]]:
    """Blocked findings for words that invite someone who can't sell yet to sell, quote or advise (or sit in on
    client meetings), or that tie pay to a sale. Call it only when the reader isn't licensed and appointed."""
    who = (first_name or "").strip() or "A recruit"
    found: List[Dict[str, str]] = []
    act = selling_words(text)
    if act:
        found.append({"code": "UNLICENSED_ACTIVITY", "words": act[0],
                      "message": "%s can't sell, quote or advise anyone, or sit in on client meetings, until "
                                 "licensed and appointed with a carrier, so the message can't invite it." % who,
                      "fix": "Change that line to something they can do now: studying, the exam, training "
                             "material or a practice role-play with you (no real clients)."})
    pay = pay_words(text)
    if pay:
        found.append({"code": "UNLICENSED_PAY", "words": pay[0],
                      "message": "No pay, bonus or reward can be tied to a sale, quote or application for someone "
                                 "who isn't licensed and appointed. Passing along a name is the most they can do.",
                      "fix": "Take the pay out. Thank them for the introduction instead."})
    return found


def income_findings(text: str) -> List[Dict[str, str]]:
    """Blocked findings for income promises or hints in a recruiting message, to anyone."""
    words = income_words(text)
    if not words:
        return []
    return [{"code": "INCOME_CLAIM", "words": words[0],
             "message": "Recruiting never promises or hints at income, so this line can't go.",
             "fix": "Talk about the training, the support and the schedule instead."}]


def read_again_line(first_name: str = "", on_tracker: bool = True) -> str:
    """The standing warning on a message to someone who isn't known to be licensed and appointed, when it passes
    the blocks (D57): no word list catches every phrasing, so the agent reads it once more. Someone who isn't on
    the recruit tracker is never said to be unlicensed: we don't know (Fable re-gate 2, S10)."""
    who = (first_name or "").strip()
    asks = "it can't ask %s to sell, quote, advise or join a client meeting, or hint at income." % (who or "them")
    if not on_tracker:
        return ("Read it once more: %s on your recruit tracker, so I can't tell whether %s licensed and appointed. "
                "Unless %s, %s" % (("%s isn't" % who) if who else "they aren't", (who + " is") if who else
                                   "they're", (who + " is") if who else "they are", asks))
    return "Read it once more: %s licensed and appointed yet, so %s" % (
        ("%s isn't" % who) if who else "they aren't", asks)


def audience_read_again_line() -> str:
    return ("Read it once more: the people who see this may not be licensed and appointed, so it can't ask them to "
            "sell, quote, advise or join a client meeting, or hint at income.")
