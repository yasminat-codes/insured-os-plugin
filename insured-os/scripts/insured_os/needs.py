"""Needs analysis (needs-analysis skill): the fact finder record, the coverage estimate and the preflight.

The fact finder lives at `clients/<household>/fact-finder.md` (audience contract C01): a private record for the
agent, one fenced ```fact block per fact with its value, status and source, and a dated list of changes. It
never holds health answers (those stay in the person's private `health_notes`), policy numbers, Social
Security, bank or ID numbers.

What the tool guarantees, so the skill's reply can't drift:
- A fact is never invented. A blank is "missing"; "unknown" is a real answer ("asked, they didn't know").
- A new value that differs from one on file never silently replaces it: it's recorded as disputed, with both
  values and both sources, until the agent corrects it (`corrections`), and the old value goes in the changes.
- The coverage estimate is labeled an estimate, lists every part it's missing, and is never a quote.
- The preflight lists what's missing or disputed, who fixes each one, runs the application gates as a dry run,
  and always says a complete fact finder isn't carrier acceptance and that signing, submitting, binding and
  paying stay with the agent and the client. Nothing here ever signs, submits, binds or pays.
"""

import math
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import households, paths, records

FILE_NAME = "fact-finder.md"
FORMAT_VERSION = 1
# The fields of one ```fact block, in order (docs/06-data-model.md, "Fact finder"). A shared contract: other
# skills read them through read_fact_finder(); add fields only at the end, never rename.
FACT_FIELDS = ("value", "status", "source", "updated", "other_value", "other_source", "other_updated")
FRONT_FIELDS = ("fact_finder_id", "household_id", "person_id", "format_version", "created_at", "updated_at",
                "review_state", "kept_by")


class NeedsError(ValueError):
    """Something the agent can fix, said in plain words."""


PRODUCTS = ("term", "whole_life", "iul", "final_expense", "annuity", "other")
LIFE_PRODUCTS = ("term", "whole_life", "iul", "final_expense", "other")
MODES = ("monthly", "quarterly", "semi_annual", "annual")
YESNO = ("yes", "no")

# key: (label, kind, owner, question to ask). owner "client" = the agent asks the client; "agent" = the agent's
# own decision or reasoning (the agent recommends; Insured OS prepares).
FACTS: Dict[str, Tuple[str, str, str, str]] = {
    "state": ("state they live in", "state", "client", "Which state do they live in?"),
    "product_interest": ("what they're interested in", "product", "client", "What kind of coverage are they asking about?"),
    "dependents": ("who depends on them", "text", "client", "Who depends on their income (spouse, children, parents)?"),
    "annual_income": ("yearly income to replace", "money", "client", "What's the yearly income the family would need replaced?"),
    "income_years": ("years of income needed", "years", "client", "For how many years would the family need that income?"),
    "debts": ("debts other than the mortgage", "money", "client", "What debts do they have besides the mortgage (cards, car, loans)?"),
    "mortgage": ("mortgage balance", "money", "client", "What's left on the mortgage?"),
    "education": ("education costs to cover", "money", "client", "How much would they want set aside for the kids' education?"),
    "final_expenses": ("final expenses", "money", "client", "What would they want set aside for final expenses?"),
    "existing_coverage": ("whether they have life insurance or annuities now", "yesno", "client",
                          "Do they have any life insurance or annuities now, including through work?"),
    "existing_coverage_amount": ("existing coverage amount", "money", "client", "How much coverage do they have now, in total?"),
    "existing_coverage_detail": ("what the existing coverage is", "text", "client",
                                 "What kind of coverage is it (work group, term, whole life, annuity) and with which carrier?"),
    "replacing": ("whether the new coverage replaces any of it", "yesno", "client",
                  "Would the new coverage replace or reduce any of what they have now?"),
    "exchange_1035": ("whether it's a 1035 exchange", "yesno", "client", "Would money move over in a 1035 exchange?"),
    "budget_monthly": ("monthly budget", "money", "client", "What monthly amount feels comfortable for them?"),
    "goals": ("what they want the coverage to do", "text", "client", "What do they want this coverage to do for the family?"),
    "beneficiary": ("beneficiary", "text", "client", "Who would they name as beneficiary?"),
    "beneficiary_relationship": ("beneficiary's relationship to them", "text", "client", "How is the beneficiary related to them?"),
    "beneficiary_birthday": ("beneficiary's date of birth", "date", "client", "What's the beneficiary's date of birth?"),
    "billing_mode": ("how they want to pay", "mode", "client",
                     "How do they want to pay: monthly, quarterly, semi-annual or annual?"),
    "health_questions": ("health questions", "health", "client",
                         "Have you gone over the carrier's health questions with them? (Their answers go in their private notes only.)"),
    "recommended_product": ("your recommended product", "product", "agent", "Which product do you recommend for them?"),
    "recommended_amount": ("your recommended coverage amount", "money", "agent", "What coverage amount do you recommend?"),
    "recommendation_reason": ("why you recommend it", "text", "agent", "In a line, why does this fit them?"),
    "annuity_premium": ("amount going into the annuity", "money", "client", "How much would go into the annuity?"),
    "bi_financial_situation": ("financial situation (best-interest worksheet)", "text", "client",
                               "What's their overall financial situation: income, expenses, other savings?"),
    "bi_liquid_assets": ("money they can reach quickly (best-interest worksheet)", "money", "client",
                         "How much do they keep in savings they can reach quickly, apart from this money?"),
    "bi_time_horizon": ("time horizon (best-interest worksheet)", "text", "client", "When might they need this money?"),
    "bi_liquidity_needs": ("access to the money (best-interest worksheet)", "text", "client",
                           "Will they need to take money out during the surrender period?"),
    "bi_risk_tolerance": ("risk tolerance (best-interest worksheet)", "risk", "client", "How do they feel about risk: low, medium or high?"),
    "bi_existing_annuities": ("annuities they have now (best-interest worksheet)", "text", "client", "Do they own any annuities now?"),
    "bi_tax_status": ("tax status, as they describe it (best-interest worksheet)", "text", "client",
                      "How do they describe their tax situation? (Recorded as they say it; tax questions go to a tax professional.)"),
    "bi_objectives": ("what they want from the annuity (best-interest worksheet)", "text", "client",
                      "What do they want the annuity to do: income later, protect savings, something else?"),
    "bi_why_this_product": ("why this annuity fits (best-interest worksheet)", "text", "agent",
                            "In your words, why is this annuity in their best interest?"),
    "best_interest_worksheet": ("best-interest worksheet", "worksheet", "agent",
                                "Have you gone through the best-interest worksheet with them and reviewed it?"),
}

BI_KEYS = [k for k in FACTS if k.startswith("bi_")]
DIME_PARTS = ("debts", "annual_income", "income_years", "mortgage", "education", "final_expenses")
STATUSES = ("confirmed", "reported")
_RISK = ("low", "medium", "high")
_HEALTH = ("not_asked", "asked")
_WORKSHEET = ("not_started", "in_progress", "done")

_OWNER_WORDS = {"client": "you, with the client", "agent": "you (your call as the licensed agent)"}


# ---------------------------------------------------------------- the coverage estimate


MAX_AMOUNT = 1e12  # no family plan needs more; anything bigger is a typo


def _num(value, label: str) -> float:
    if value is None or str(value).strip() == "":
        return 0.0
    s = str(value).strip().replace("$", "").replace(" ", "")
    if "," in s:
        # commas only as thousands separators: "1,200,000" yes, "1,2" no
        if not re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?[kKmM]?", s):
            raise NeedsError("I can't read %r as a number for %s." % (value, label))
        s = s.replace(",", "")
    try:
        if s.lower().endswith("k"):
            n = float(s[:-1]) * 1000
        elif s.lower().endswith("m"):
            n = float(s[:-1]) * 1000000
        else:
            n = float(s)
    except (ValueError, OverflowError):
        raise NeedsError("I can't read %r as a number for %s." % (value, label))
    if not math.isfinite(n) or n > MAX_AMOUNT:
        raise NeedsError("I can't read %r as a number for %s." % (value, label))
    if n < 0:
        raise NeedsError("%s can't be below zero." % label.capitalize())
    return n


def _years(value) -> float:
    """Years of income: rounded to whole years first, then 1 to 50."""
    n = int(math.floor(_num(value, "years of income needed") + 0.5))  # half up: 10.5 is 11
    if n < 1 or n > 50:
        raise NeedsError("Years of income needed should be between 1 and 50.")
    return float(n)


def money_words(n) -> str:
    n = int(round(float(n)))
    return "$" + "{:,}".format(n)


def dime_estimate(income=None, years=None, debts=None, mortgage=None, education=None, final_expenses=None,
                  existing=None) -> Dict[str, object]:
    """A DIME-style starting point: debts + income x years + mortgage + education (+ final expenses), less the
    coverage they already have. Always labeled an estimate, never a quote; parts not given are listed."""
    given = {"annual_income": income, "income_years": years, "debts": debts, "mortgage": mortgage,
             "education": education, "final_expenses": final_expenses}
    missing = [k for k in ("annual_income", "income_years", "debts", "mortgage", "education")
               if given[k] is None or str(given[k]).strip() == ""]
    inc = _num(income, "income")
    yrs = _years(years) if "income_years" not in missing else 0.0
    parts = {
        "debts": _num(debts, "debts"),
        "income": inc * yrs,
        "mortgage": _num(mortgage, "mortgage"),
        "education": _num(education, "education"),
        "final_expenses": _num(final_expenses, "final expenses"),
    }
    need = sum(parts.values())
    if need > MAX_AMOUNT:
        raise NeedsError("Those parts add up to more than I can read as a real need. Check the numbers.")
    ex = str(existing).strip().lower() if existing is not None else ""
    if ex in ("no", "none", "nothing"):
        existing, ex = 0, "0"
    existing_known = existing is not None and ex not in ("", "unknown")
    have = _num(existing, "existing coverage") if existing_known else 0.0
    gap = max(0.0, need - have)
    # A figure only once the core of the need is known: income with its years, or the debts or the mortgage.
    # Final expenses or education alone would be a number the agent could repeat with most of it missing.
    core_known = (("annual_income" not in missing and "income_years" not in missing)
                  or "debts" not in missing or "mortgage" not in missing)
    enough = core_known and (need > 0 or not missing)
    out = {
        "result": "ok" if enough else "not_enough",
        "label": "estimate",
        "estimate": int(round(gap)) if enough else None,
        "total_need": int(round(need)),
        "existing_coverage": int(round(have)) if existing_known else None,
        "parts": {k: int(round(v)) for k, v in parts.items()},
        "missing_inputs": missing,
        "complete": enough and not missing and existing_known,
    }
    out["say"] = _dime_say(out, [])
    return out


def _dime_say(out: Dict[str, object], disputed: List[str]) -> List[str]:
    missing = [FACTS[k][0] for k in out["missing_inputs"]]
    if out["estimate"] is None:
        lines = ["There isn't enough yet for a coverage estimate: %s %s still missing." %
                 (_join(missing) or "the income, debts and mortgage", "is" if len(missing) == 1 else "are")]
    elif out["total_need"] == 0:
        lines = ["The parts given add up to nothing left to cover, so there's no coverage gap to estimate. It's an "
                 "estimate to talk through, not a quote."]
    elif out["estimate"] == 0 and out["existing_coverage"]:
        lines = ["What they have now (%s) is more than the %s these parts add up to, so this estimate shows no gap. "
                 "It's an estimate to talk through, not a quote." % (money_words(out["existing_coverage"]),
                                                                    money_words(out["total_need"]))]
        if missing:
            lines.append("It leaves out %s, which %s still missing." % (_join(missing),
                                                                        "is" if len(missing) == 1 else "are"))
    elif missing:
        lines = ["Partial estimate so far: %s, leaving out %s, which %s still missing. It's an estimate to talk "
                 "through, not a quote; prices come only from the carrier's quote tool, and the carrier decides "
                 "after underwriting." % (money_words(out["estimate"]), _join(missing),
                                          "is" if len(missing) == 1 else "are")]
    else:
        lines = ["Rough coverage estimate: %s. It's an estimate to talk through, not a quote; prices come only from "
                 "the carrier's quote tool, and the carrier decides after underwriting." % money_words(out["estimate"])]
    if disputed:
        lines.append("It also leaves out %s, which %s in dispute until you settle it."
                     % (_join(disputed), "is" if len(disputed) == 1 else "are"))
    if out["existing_coverage"] is None and out["estimate"] is not None:
        lines.append("It doesn't take off any coverage they already have, because that's still unknown. "
                     "Ask about existing coverage before going further.")
    return lines


def shown(key: str, value) -> str:
    """A stored value in words for the reply: money with a dollar sign, the rest as it is."""
    v = str(value or "")
    if key in FACTS and FACTS[key][1] == "money" and v.isdigit():
        return money_words(int(v))
    return v.replace("_", " ")


def _join(items: List[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# ---------------------------------------------------------------- reading and checking values


_US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())


def _clean_value(key: str, value, today: Optional[date] = None) -> str:
    """The value as it's stored, or a NeedsError saying what's wrong. "unknown" is always allowed."""
    if key not in FACTS:
        raise NeedsError("I don't keep %r in the fact finder. Use one of the fact names in the skill's "
                         "fact finder reference." % key)
    label, kind = FACTS[key][0], FACTS[key][1]
    if isinstance(value, bool):
        value = "yes" if value else "no"
    s = " ".join(str(value if value is not None else "").split())
    if s == "":
        raise NeedsError("No value given for %s. Leave it out instead; a blank is missing, never filled in." % label)
    low = s.lower()
    if low in ("unknown", "not sure", "don't know", "dont know"):
        return "unknown"
    if kind == "money":
        return str(int(round(_num(s, label))))
    if kind == "years":
        return str(int(_years(s)))
    if kind == "yesno":
        if low in ("yes", "y", "true", "1"):
            return "yes"
        if low in ("no", "n", "false", "0"):
            return "no"
        raise NeedsError("For %s say yes, no or unknown." % label)
    if kind == "state":
        from .compliance import rules as rules_mod
        st = rules_mod.norm_state(s)
        if not st or st not in _US_STATES:
            raise NeedsError("Give the state as two letters, like TX (one of the 50 states or DC).")
        return st
    if kind == "product":
        p = low.replace(" ", "_").replace("-", "_")
        p = {"whole": "whole_life", "fe": "final_expense", "indexed_universal_life": "iul", "fixed_annuity": "annuity",
             "fia": "annuity", "indexed_annuity": "annuity", "fixed_indexed_annuity": "annuity", "myga": "annuity",
             "spia": "annuity", "term_life": "term"}.get(p, p)
        if p not in PRODUCTS:
            raise NeedsError("For %s use one of: term, whole life, IUL, final expense, annuity or other." % label)
        return p
    if kind == "mode":
        m = low.replace(" ", "_").replace("-", "_")
        m = {"semiannual": "semi_annual", "yearly": "annual", "month": "monthly"}.get(m, m)
        if m not in MODES:
            raise NeedsError("For %s use monthly, quarterly, semi-annual or annual." % label)
        return m
    if kind == "risk":
        if low not in _RISK:
            raise NeedsError("For %s use low, medium or high." % label)
        return low
    if kind == "health":
        h = low.replace(" ", "_")
        if h not in _HEALTH:
            raise NeedsError("For health questions the fact finder only keeps asked or not_asked. Their answers "
                             "go in the person's private health notes, never here.")
        return h
    if kind == "worksheet":
        w = low.replace(" ", "_").replace("-", "_")
        if w not in _WORKSHEET:
            raise NeedsError("For the best-interest worksheet use not_started, in_progress or done.")
        return w
    if kind == "date":
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            raise NeedsError("Give %s as a date like 1990-04-12." % label)
        if today is not None and d > today:
            raise NeedsError("%s can't be in the future (%s)." % (label[:1].upper() + label[1:], d.isoformat()))
        return d.isoformat()
    # free text: plain words only, nothing private
    _private_check(s, label)
    if len(s) > 300:
        raise NeedsError("%s is longer than 300 characters. Keep it to a line or two; the details belong in "
                         "your notes." % (label[:1].upper() + label[1:]))
    return s.replace('"', "'")


# Health and underwriting words the shared scanner doesn't catch on its own. Kept here (not imported from a
# private name in another module) so a rename elsewhere can't quietly switch them off.
# Health and underwriting words the shared scanner doesn't catch on its own. Kept here (not imported from a
# private name in another module) so a rename elsewhere can't quietly switch them off. Two levels:
# _HEALTH_SURE is a health detail; _HEALTH_MAYBE has an everyday sense too ("works at the hospital", "sick pay"),
# so it's held back with a softer line and never called a health note.
_HEALTH_SURE = re.compile(
    r"\b(mri|ct scan|x-?ray|biops(?:y|ies)|oncolog\w*|cardiolog\w*|exam results?|lab results?|labs|"
    r"blood (?:pressure|work|test)s?|cholesterol|surgery|diagnos\w*|prescri\w*|medications?|meds|dialysis|"
    r"tumou?r|pregnan\w*|remission|cpap|sleep apnea|bmi|weight \d+|\d+ ?(?:lbs?|pounds)|dui|dwi|on disability|"
    r"nicotine|vap(?:e|es|ing|er)|anxiety|pacemaker|wheelchair|overweight|obes(?:e|ity)|autis\w*|"
    r"hep(?:atitis)? ?[abc]|hospice|(?:medical|health|heart|pre-?existing|chronic) conditions?|"
    r"terminal(?:ly)? ill(?!ness\s+rider)\w*|(?:kidney|liver) (?:disease|failure|problems?|issues?|transplant|"
    r"stones?|damage)|alcoholi(?:sm|c))\b|\b\d'\s?\d{1,2}\"?\s*(?:and|,)?\s*\d{2,3}\b", re.I)
_HEALTH_MAYBE = re.compile(
    r"\b(hospital\w*|stroke(?!\s+of\s+luck)|therap(?:y|ist)|rehab|disabled|illness(?!\s+rider)|"
    r"sick(?!\s+(?:pay|leave|days?|of)\b)|bypass(?!\s+trust)|special needs(?!\s+trust)|"
    r"alcohol(?!\s+licen[cs]e)\b|terminal(?:ly)?\s+ill)\b|\b\d'\s?\d{1,2}\b", re.I)
_ID_NUMBER = re.compile(r"\b(?:driver'?s? licen[cs]e|passport)\b|\bDL\s*#?\s*[A-Z0-9]{5,}\b", re.I)


class PrivateDetail(NeedsError):
    """A value held back: kind "health" (a health detail), "check" (it may be one) or "private" (a number)."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind


def _health_level(text: str) -> str:
    from .compliance import content
    if content.scan_health(text, "sms") or _HEALTH_SURE.search(text):
        return "health"
    if _HEALTH_MAYBE.search(text):
        return "check"
    return ""


def _has_private_number(text: str) -> bool:
    from .compliance import content
    _fixed, found = content.scan_sensitive(text, "sms")
    return any(f.get("severity") in ("blocked", "fixed") for f in found) or bool(_ID_NUMBER.search(text))


def _private_check(text: str, label: str) -> None:
    """Plain words only: no health detail and no private number. Refused, never rewritten."""
    cap = label[:1].upper() + label[1:]
    level = _health_level(text)
    if level == "health":
        raise PrivateDetail("%s has a health detail in it, and health answers never go in the fact finder; they "
                            "stay in the person's private health notes." % cap, "health")
    if level == "check":
        raise PrivateDetail("%s may have a health detail in it. If it does, it stays in their private health "
                            "notes; if it doesn't, reword it and I'll save it." % cap, "check")
    if _has_private_number(text):
        raise PrivateDetail("%s has a number that has to stay private (a policy, Social Security, bank or ID "
                            "number). Leave it out." % cap, "private")


# ---------------------------------------------------------------- the record file


HEALTH_NOTE_PHRASE = "the health note"


def screen(text: str) -> Dict[str, object]:
    """Is there a health detail or a private number in what the agent wants kept? Never echoes the text: the
    reply calls a sure health detail only "the health note" and never names a condition, drug, symptom or
    reading. A word that only may be one ("check") is never called a health note."""
    t = " ".join(str(text or "").split())
    level = _health_level(t)
    private = _has_private_number(t)
    say = []
    if level == "health":
        say.append("I kept the health note out of the fact finder: health details go only in the person's private "
                   "health notes, never in the fact finder, a draft, a task or a reply.")
    elif level == "check":
        say.append("This may have a health detail in it. If it does, it stays in their private health notes; if "
                   "it doesn't, reword it and I'll save it.")
    if private:
        say.append("That has a number that has to stay private (a policy, Social Security, bank or ID number), so "
                   "it stays out of the fact finder.")
    result = level or ("private" if private else "clear")
    return {"result": result, "health": level == "health", "may_be_health": level == "check",
            "private_number": private, "refer_to_as": HEALTH_NOTE_PHRASE if level == "health" else "", "say": say}


def household_dir(data_dir, which: str) -> Path:
    try:
        return households.find_household(data_dir, which)
    except households.NeedsQuestion as exc:
        raise NeedsError("%s Say which one." % exc)
    except households.HouseholdError as exc:
        raise NeedsError("%s The fact finder is kept with a household, so make the household first "
                         "(client profiles), then run it again." % exc)


def fact_finder_path(hh_dir) -> Path:
    return Path(hh_dir) / FILE_NAME


def read_record(hh_dir) -> Dict[str, object]:
    """The fact finder as stored. Facts and fields this version doesn't know, extra frontmatter keys and any
    section of the agent's own are kept in "extra" and written back unchanged, so an older tool never drops
    what a newer one (or the agent) added. "readable" is False when the file is there but isn't a fact finder
    this version can safely rewrite (no frontmatter, no Facts section, or a newer format)."""
    p = fact_finder_path(hh_dir)
    if not p.is_file():
        return {"exists": False, "readable": True, "front": {}, "facts": {}, "changes": [],
                "extra": {"front": {}, "blocks": [], "fields": {}, "sections": []}}
    text = records.read_text(p)
    fm, body = records.split_frontmatter(text)
    front = records.parse_key_values(fm) if fm else {}
    readable = bool(front) and any(l.strip().lower() == "## facts" for l in body.splitlines())
    try:
        if int(str(front.get("format_version") or "1")) > FORMAT_VERSION:
            readable = False
    except ValueError:
        readable = False
    extra = {"front": {k: v for k, v in front.items() if k not in FRONT_FIELDS}, "blocks": [], "fields": {},
             "sections": []}
    facts = {}
    for raw in records.parse_blocks(body, "fact"):
        key = str(raw.get("key") or "").strip()
        if key in FACTS:
            facts[key] = {k: ("" if raw.get(k) is None else str(raw.get(k))) for k in FACT_FIELDS}
            more = {k: v for k, v in raw.items() if k not in FACT_FIELDS and k != "key"}
            if more:
                extra["fields"][key] = more
        elif key:
            extra["blocks"].append(raw)
    changes, section, buf, fenced, other_block = [], None, [], False, None
    for line in body.splitlines():
        if line.startswith("```"):
            opening = not fenced
            fenced = not fenced
            if section not in (None, "facts", "changes"):
                buf.append(line)
            elif opening and line[3:].strip().lower() != "fact":
                other_block = [line]  # a block of another kind (a note): carried through as it is
            elif not opening and other_block is not None:
                other_block.append(line)
                extra["sections"].append(other_block)
                other_block = None
            continue
        if fenced:
            if section not in (None, "facts", "changes"):
                buf.append(line)
            elif other_block is not None:
                other_block.append(line)
            continue
        if line.startswith("## "):
            if section not in (None, "facts", "changes"):
                extra["sections"].append(buf)
            section = line[3:].strip().lower()
            buf = [line]
            continue
        if section == "changes" and line.startswith("- "):
            changes.append(line[2:].strip())
        elif section in ("facts", "changes"):
            if line.strip():
                extra["sections"].append([line])  # a line of the agent's own, kept after the changes
        elif section is not None:
            buf.append(line)
    if section not in (None, "facts", "changes"):
        extra["sections"].append(buf)
    return {"exists": True, "readable": readable, "front": front, "facts": facts, "changes": changes,
            "extra": extra}


def _q(v) -> str:
    """One quoted line: whitespace (newlines too) collapsed, so a value can never add a key of its own."""
    return '"%s"' % " ".join(str(v if v is not None else "").split()).replace('"', "'")


def _render(front: Dict[str, object], facts: Dict[str, Dict[str, str]], changes: List[str],
            extra: Optional[Dict[str, object]] = None) -> str:
    extra = extra or {}
    out = ["---"]
    for k in FRONT_FIELDS:
        out.append("%s: %s" % (k, _q(front.get(k, ""))))
    for k, v in (extra.get("front") or {}).items():
        if re.fullmatch(r"[A-Za-z0-9_]+", str(k)):
            out.append("%s: %s" % (k, _q(v)))
    out += ["---", "", "# Fact finder", "",
            "Private record for the agent, kept by Insured OS (needs analysis). Health answers are never kept here; "
            "they stay in the person's private health notes. Numbers here are what was said, not a quote.", "",
            "## Facts", ""]
    fields = extra.get("fields") or {}
    for key in FACTS:
        f = facts.get(key)
        if not f:
            continue
        out.append("```fact")
        out.append("key: %s" % key)
        for k in FACT_FIELDS:
            out.append("%s: %s" % (k, _q(f.get(k, ""))))
        for k, v in (fields.get(key) or {}).items():
            if re.fullmatch(r"[A-Za-z0-9_]+", str(k)):
                out.append("%s: %s" % (k, _q(v)))
        out.append("```")
        out.append("")
    for raw in extra.get("blocks") or []:
        out.append("```fact")
        out.append("key: %s" % " ".join(str(raw.get("key")).split()))
        for k, v in raw.items():
            if k != "key" and re.fullmatch(r"[A-Za-z0-9_]+", str(k)):
                out.append("%s: %s" % (k, _q(v)))
        out.append("```")
        out.append("")
    out += ["## Changes", ""]
    out += ["- %s" % c for c in changes]
    for sec in extra.get("sections") or []:
        out += [""] + [l for l in sec]
    return "\n".join(out).rstrip() + "\n"


def _stamp(now: Optional[datetime], data_dir) -> Tuple[str, str]:
    """(a UTC time with a Z for the record's timestamps, the agent's own day for the dated lines). The day comes
    from records.agent_today, the same as every other dated line in the plugin."""
    now = now or datetime.now(timezone.utc)
    return records.utc_stamp(now), records.agent_today(data_dir, now).isoformat()


_RECOMMENDATION_KEYS = ("recommended_product", "recommended_amount", "recommendation_reason", "bi_why_this_product")


def _fresh(value: str, status: str, source: str, day: str) -> Dict[str, str]:
    return {"value": value, "status": "unknown" if value == "unknown" else status, "source": source,
            "updated": day, "other_value": "", "other_source": "", "other_updated": ""}


def _plan_line(p: Dict[str, object], dry_run: bool) -> str:
    """One planned change in plain words, labels and dollar signs, never a fact key."""
    key = p["key"]
    label = FACTS[key][0]
    cap = label[:1].upper() + label[1:]
    val = shown(key, p.get("value"))
    ch = p["change"]
    if ch == "added":
        return "%s: %s (%s)." % (cap, val, "would be added" if dry_run else "added")
    if ch == "answered":
        return "%s: %s, answering what was unknown." % (cap, val)
    if ch == "corrected":
        return "%s: %s, correcting %s." % (cap, val, shown(key, p.get("was")))
    if ch == "confirmed":
        return "%s: %s, now confirmed." % (cap, val)
    if ch == "disputed":
        return "%s: %s on file, %s now; kept both, in dispute for you to settle." % (
            cap, shown(key, p.get("value")), shown(key, p.get("other_value")))
    if ch == "kept_known":
        return "%s: kept as %s; an unknown answer doesn't replace one on file." % (cap, val)
    if ch == "unchanged_still_disputed":
        return "%s: still in dispute; say which is right and I'll save it as your correction." % cap
    return "%s: %s, no change." % (cap, val)


def _client_states(cleaned, current, front_hh) -> List[str]:
    """Every state the client might be in: the new value, else both sides of a disputed state, else the one on
    file, else the household file's. A disputed state never quietly falls back to one side."""
    if "state" in cleaned and cleaned["state"] != "unknown":
        return [cleaned["state"]]
    f = current.get("state") or {}
    if f.get("status") == "disputed":
        return [v for v in (f.get("value"), f.get("other_value")) if v not in ("", "unknown", None)]
    if f.get("value") not in ("", "unknown", None):
        return [f.get("value")]
    from .compliance import rules as rules_mod
    st = rules_mod.norm_state(front_hh.get("state") or "")
    return [st] if st else []


def _unlicensed(data_dir, states: List[str], today) -> List[str]:
    from .compliance import rules as rules_mod
    licensed = rules_mod.licensed_states(data_dir, on=today)
    if licensed is None:
        return []
    return [st for st in states if st and st not in licensed]


def _client_state(cleaned, current, front_hh) -> str:
    states = _client_states(cleaned, current, front_hh)
    return states[0] if states else ""


def record_facts(data_dir, which: str, facts: Dict[str, object], source: str, status: str = "confirmed",
                 corrections=(), person_id: str = "", now: Optional[datetime] = None,
                 dry_run: bool = False) -> Dict[str, object]:
    """Merge facts into the household's fact finder. All or nothing: any fact that can't be kept refuses the
    whole save, so nothing half-written is left. dry_run shows the plan and writes nothing."""
    if not isinstance(facts, dict) or not facts:
        raise NeedsError("No facts given.")
    if status not in STATUSES:
        raise NeedsError("Status is confirmed (you checked it with the client) or reported (from notes or a "
                         "third party).")
    source = " ".join(str(source or "").split())
    if not source:
        raise NeedsError("Say where these facts came from (for example \"call with the client, 2026-11-22\").")
    _private_check(source, "source")
    corrections = set(c for c in (corrections or ()) if c)
    unknown_corrections = [c for c in corrections if c not in facts]
    if unknown_corrections:
        raise NeedsError("A correction names %s, but no new value was given for it." % _join(unknown_corrections))
    hh = household_dir(data_dir, which)
    hh_data = households.load_household(hh)
    front_hh = hh_data["household"]
    person_id = " ".join(str(person_id or "").split())
    if person_id:
        known = {str(p.get("person_id") or "").strip() for p in hh_data.get("people") or []}
        if person_id not in known:
            raise NeedsError("%s isn't one of the people in this household. Check the person and try again."
                             % person_id.replace('"', "'")[:40])
    stamp, day = _stamp(now, data_dir)
    today = date.fromisoformat(day)
    cleaned, refused = {}, []
    for key, value in facts.items():
        try:
            cleaned[key] = _clean_value(key, value, today=today)
        except NeedsError as exc:
            refused.append({"key": key, "why": str(exc), "kind": getattr(exc, "kind", "")})
    for key in _RECOMMENDATION_KEYS:
        if key in cleaned and status != "confirmed":
            refused.append({"key": key, "why": "Your recommendation is yours to make, so it's saved only as confirmed "
                                               "by you."})
    with paths.file_lock(fact_finder_path(hh)):
        rec = read_record(hh)
        if not rec["readable"]:
            raise NeedsError("I can't read their fact finder safely (it may have been edited by hand, caught in a "
                             "sync conflict, or made by a newer version), so I haven't changed it. Have a look at "
                             "it, or ask me to show what I can read.")
        current = dict(rec["facts"])
        recs = [k for k in ("recommended_product", "recommended_amount", "recommendation_reason")
                if k in cleaned and cleaned[k] != "unknown"]
        if recs:
            bad = _unlicensed(data_dir, _client_states(cleaned, current, front_hh), today)
            if bad:
                st = _join(bad)
                refused.append({"key": recs[0], "why": "You aren't licensed in %s, so no recommendation goes on "
                                                       "file for them there; a referral to an agent licensed in "
                                                       "%s is the way forward." % (st, st)})
        merged = {k: dict(v) for k, v in current.items()}
        plan = []
        for key, value in cleaned.items():
            old = merged.get(key)
            if old is not None and old.get("status") == "disputed":
                if key in corrections:
                    # The agent settled the dispute: their correction wins, whichever side (or new value) it
                    # names, and the change line keeps what was dropped.
                    dropped = [v for v in (old.get("value"), old.get("other_value"))
                               if v not in ("", None) and v != value]
                    merged[key] = _fresh(value, "confirmed", source, day)  # a correction is the agent's own call
                    plan.append({"key": key, "change": "corrected", "value": value,
                                 "was": dropped[0] if dropped else value, "also_dropped": dropped[1:],
                                 "settled": True})
                elif value in (old.get("value"), old.get("other_value")):
                    plan.append({"key": key, "change": "unchanged_still_disputed", "value": old.get("value"),
                                 "other_value": old.get("other_value")})
                else:
                    refused.append({"key": key, "why": "%s is already in dispute (%s and %s). Settle that first by "
                                                       "saying which is right as a correction; a third answer "
                                                       "isn't added on top." % (
                                                           FACTS[key][0][:1].upper() + FACTS[key][0][1:],
                                                           shown(key, old.get("value")),
                                                           shown(key, old.get("other_value")))})
                continue
            if old is None or old.get("value", "") in ("",):
                merged[key] = _fresh(value, status, source, day)
                plan.append({"key": key, "change": "added", "value": value})
            elif value == "unknown" and old.get("value") not in ("", "unknown") and key not in corrections:
                # "they didn't know" never puts a known answer into dispute
                plan.append({"key": key, "change": "kept_known", "value": old.get("value")})
            elif old.get("value") == value:
                new_status = "confirmed" if (status == "confirmed" or old.get("status") == "confirmed") else old.get("status")
                if value == "unknown":
                    new_status = "unknown"
                merged[key] = dict(old, status=new_status, source=source if status == "confirmed" else old.get("source"),
                                   updated=day)
                plan.append({"key": key, "change": "confirmed" if new_status != old.get("status") else "unchanged",
                             "value": value})
            elif old.get("value") == "unknown" and key not in corrections:
                merged[key] = _fresh(value, status, source, day)
                plan.append({"key": key, "change": "answered", "value": value, "was": "unknown"})
            elif key in corrections:
                merged[key] = _fresh(value, "confirmed", source, day)  # a correction is the agent's own call
                plan.append({"key": key, "change": "corrected", "value": value, "was": old.get("value")})
            else:
                merged[key] = dict(old, status="disputed", other_value=value, other_source=source, other_updated=day)
                plan.append({"key": key, "change": "disputed", "value": old.get("value"), "source": old.get("source"),
                             "updated": old.get("updated"), "other_value": value, "other_source": source,
                             "other_updated": day})
        if "best_interest_worksheet" in cleaned and cleaned["best_interest_worksheet"] == "done":
            gaps = [k for k in BI_KEYS if (merged.get(k) or {}).get("value", "") in ("", "unknown")
                    or (merged.get(k) or {}).get("status") == "disputed"]
            if gaps:
                refused.append({"key": "best_interest_worksheet",
                                "why": "The best-interest worksheet can't be marked done while %s %s missing, unknown "
                                       "or in dispute." % (_join([FACTS[k][0] for k in gaps]),
                                                          "is" if len(gaps) == 1 else "are")})
        if refused:
            health = any(r.get("kind") == "health" for r in refused)
            return {"result": "refused", "saved": False, "refused": refused, "health": health,
                    "may_be_health": any(r.get("kind") == "check" for r in refused),
                    "refer_to_as": HEALTH_NOTE_PHRASE if health else "",
                    "say": ["Nothing was saved. " + " ".join(r["why"] for r in refused)]}
        disputed_now = [p for p in plan if p["change"] == "disputed"]
        out = {"result": "planned" if dry_run else "saved", "saved": not dry_run, "household_id":
               str(front_hh.get("household_id") or ""), "plan": plan,
               "disputed": [{"key": p["key"], "label": FACTS[p["key"]][0], "value": p["value"],
                             "other_value": p["other_value"]} for p in disputed_now]}
        say = []
        if disputed_now:
            say.append("%s didn't match what's on file, so %s both and %s %s in dispute for you to settle: %s."
                       % ("One fact" if len(disputed_now) == 1 else "%d facts" % len(disputed_now),
                          "saving would keep" if dry_run else "I kept",
                          "mark" if dry_run else "marked",
                          "it" if len(disputed_now) == 1 else "them",
                          "; ".join("%s (%s on file, %s now)" % (FACTS[p["key"]][0], shown(p["key"], p["value"]),
                                                                      shown(p["key"], p["other_value"]))
                                    for p in disputed_now)))
        for p in plan:
            if p.get("settled"):
                label = FACTS[p["key"]][0]
                say.append("The dispute over %s %s settled as %s; the change list keeps the %s it replaced."
                           % (label, "would be" if dry_run else "is", shown(p["key"], p["value"]),
                              " and ".join(shown(p["key"], v) for v in [p["was"]] + p["also_dropped"])))
        state_plan = [p for p in plan if p["key"] == "state"
                      and p["change"] in ("corrected", "answered", "added", "disputed")]
        if "state" in cleaned and cleaned["state"] != "unknown" and state_plan:
            has_rec = any((merged.get(k) or {}).get("value") not in ("", "unknown", None)
                          for k in ("recommended_product", "recommended_amount"))
            bad = _unlicensed(data_dir, [cleaned["state"]], today)
            if has_rec and bad and state_plan[0]["change"] == "disputed":
                say.append("Their state is now in dispute, and you aren't licensed in %s, so the recommendation on "
                           "file can't go ahead until you settle it; if they're in %s, a referral to an agent "
                           "licensed there is the way forward." % (bad[0], bad[0]))
            elif has_rec and bad:
                say.append("They%s in %s, where you aren't licensed, so the recommendation on file can't go "
                           "ahead there; a referral to an agent licensed in %s is the way forward. The "
                           "recommendation stays in the record's history."
                           % ("'d be" if dry_run else "'re now", bad[0], bad[0]))
        out["say"] = say
        out["plan_say"] = [_plan_line(p, dry_run) for p in plan]
        if dry_run:
            return out
        front = dict(rec["front"])
        if not rec["exists"]:
            front.update({"fact_finder_id": "FF-%s" % (front_hh.get("household_id") or hh.name),
                          "household_id": str(front_hh.get("household_id") or ""),
                          "created_at": stamp, "kept_by": "needs-analysis"})
        front["format_version"] = str(FORMAT_VERSION)
        front["person_id"] = person_id or front.get("person_id") or str(front_hh.get("primary_person_id") or "")
        front["updated_at"] = stamp
        front["review_state"] = "agent_reviewed"
        changes = list(rec["changes"])
        for p in plan:
            label = FACTS[p["key"]][0]
            if p["change"] == "corrected" and p.get("settled"):
                changes.append("%s: %s corrected from %s to %s, dispute settled%s (%s)"
                               % (day, label, p["was"], p["value"],
                                  "; %s also dropped" % " and ".join(p["also_dropped"]) if p["also_dropped"] else "",
                                  source))
            elif p["change"] == "corrected":
                changes.append("%s: %s corrected from %s to %s (%s)" % (day, label, p["was"], p["value"], source))
            elif p["change"] == "answered":
                changes.append("%s: %s answered: %s, was unknown (%s)" % (day, label, p["value"], source))
            elif p["change"] == "disputed":
                changes.append("%s: %s in dispute: %s on file, %s from %s" % (day, label, p["value"],
                                                                              p["other_value"], source))
            elif p["change"] == "added":
                changes.append("%s: %s added (%s)" % (day, label, source))
            elif p["change"] == "confirmed":
                changes.append("%s: %s confirmed with the client (%s)" % (day, label, source))
        paths.write_text_safely(fact_finder_path(hh), _render(front, merged, changes, rec["extra"]))
        out["record"] = {"exists": True}
        return out



# ---------------------------------------------------------------- reading it back


def _val(facts, key) -> str:
    """A settled-enough value for lookups: "" when disputed or unknown, so the next source is tried."""
    f = facts.get(key) or {}
    if f.get("status") == "disputed" or f.get("value") == "unknown":
        return ""
    return f.get("value", "")


# Fact-finder keys as the application helper names them (OP10). One place, so both skills agree.
APPLICATION_KEY_MAP = {
    "recommended_amount": "face_amount",
    "recommended_product": "product_type",
    "beneficiary": "beneficiaries",
    "beneficiary_relationship": "beneficiary_relationship",
    "beneficiary_birthday": "beneficiary_dob",
    "billing_mode": "billing_mode",
    "state": "state",
    "existing_coverage": "existing_coverage",
    "existing_coverage_amount": "existing_coverage_amount",
    "existing_coverage_detail": "existing_coverage_detail",
    "replacing": "replacing",
    "exchange_1035": "exchange_1035",
}


def read_fact_finder(path) -> Dict[str, Dict[str, str]]:
    """The shared reader for a fact finder (docs/06-data-model.md, "Fact finder"). Other skills (the
    application helper) call this instead of parsing the file. Stable shape:

        {fact_key: {"value": str, "status": str, "source": str, "recorded": str,
                    "settled": bool, "other_value": str, "other_source": str, "other_recorded": str}}

    `path` is the fact-finder file or its household folder. A missing file gives {}. Only a fact the agent
    confirmed is settled ("settled": True). A disputed fact never hands over a value: "value" is "" and both
    sides are in other fields ("disputed_values"). A reported fact keeps its value but "settled" is False, so it
    is never treated as authoritative; "unknown" (asked, they didn't know) also has "value" "" and is missing.
    """
    p = Path(path)
    hh = p if p.is_dir() else p.parent
    if not (hh / FILE_NAME).is_file():
        return {}
    out = {}
    for key, f in read_record(hh)["facts"].items():
        status = f.get("status", "")
        value = f.get("value", "")
        row = {"value": value, "status": status, "source": f.get("source", ""), "recorded": f.get("updated", ""),
               "settled": status == "confirmed" and value not in ("", "unknown"),
               "other_value": "", "other_source": "", "other_recorded": ""}
        if status == "disputed":
            row.update(value="", other_value=f.get("other_value", ""), other_source=f.get("other_source", ""),
                       other_recorded=f.get("other_updated", ""),
                       disputed_values=[{"value": value, "source": f.get("source", ""),
                                         "recorded": f.get("updated", "")},
                                        {"value": f.get("other_value", ""), "source": f.get("other_source", ""),
                                         "recorded": f.get("other_updated", "")}])
        if value == "unknown":
            row["value"] = ""
        out[key] = row
    return out


def show(data_dir, which: str) -> Dict[str, object]:
    hh = household_dir(data_dir, which)
    rec = read_record(hh)
    rows = []
    for key, f in rec["facts"].items():
        row = {"key": key, "label": FACTS[key][0], "value": f.get("value"), "status": f.get("status"),
               "source": f.get("source"), "updated": f.get("updated")}
        if f.get("status") == "disputed":
            row.update(other_value=f.get("other_value"), other_source=f.get("other_source"),
                       other_updated=f.get("other_updated"))
        rows.append(row)
    return {"result": "ok", "exists": rec["exists"], "household_id": str(rec["front"].get("household_id") or ""),
            "facts": rows, "changes": rec["changes"]}


def dime_from_record(data_dir, which: str, now=None) -> Dict[str, object]:
    hh = household_dir(data_dir, which)
    facts = read_record(hh)["facts"]
    front_hh = households.load_household(hh)["household"]

    def get(k):
        v = _val(facts, k)
        return None if v in ("", "unknown") else v

    existing = None
    ec = _val(facts, "existing_coverage")
    contradiction = ec == "no" and get("existing_coverage_amount") not in (None, "0")
    if ec == "no" and not contradiction:
        existing = 0
    elif ec == "yes" and get("existing_coverage_amount") is not None:
        existing = get("existing_coverage_amount")
    out = dime_estimate(get("annual_income"), get("income_years"), get("debts"), get("mortgage"),
                        get("education"), get("final_expenses"), existing)
    used = [k for k in DIME_PARTS + ("existing_coverage", "existing_coverage_amount") if get(k) is not None]
    reported = [k for k in used if (facts.get(k) or {}).get("status") == "reported"]
    out["reported_inputs"] = [FACTS[k][0] for k in reported]
    if reported and out["estimate"] is not None:
        out["complete"] = False
        out["say"].append("It uses %s as reported, not yet checked with the client." % _join(out["reported_inputs"]))
    if contradiction:
        out["complete"] = False
        out["say"].append("Their file says they have no coverage now but also lists %s of it, so I didn't take any "
                          "off. Check which is right." % shown("existing_coverage_amount",
                                                               get("existing_coverage_amount")))
    disputed_keys = [k for k in DIME_PARTS + ("existing_coverage", "existing_coverage_amount")
                     if (facts.get(k) or {}).get("status") == "disputed"]
    if disputed_keys:
        out["missing_inputs"] = [k for k in out["missing_inputs"] if k not in disputed_keys]
        out["disputed_inputs"] = [FACTS[k][0] for k in disputed_keys]
        out["complete"] = False
        out["say"] = _dime_say(out, out["disputed_inputs"]) + [l for l in out["say"] if l.startswith(("It uses ", "Their file says"))]
    from .compliance import rules as rules_mod
    day = records.agent_today(data_dir, now)
    states = _client_states({}, facts, front_hh)
    bad = _unlicensed(data_dir, states, day)
    known = rules_mod.licensed_states(data_dir, on=day) is not None and bool(states)
    out["licensed_in_state"] = (not bad) if known else None  # None: not known, never read as cleared
    if bad:
        out["say"].insert(0, "You aren't licensed in %s, so this is for your own notes and a referral, not a "
                             "recommendation or quote for them." % _join(bad))
    return out


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _on(day: str) -> str:
    return " (%s)" % day if day else ""


def required_keys(facts, product_hint: str = "") -> List[str]:
    product = _val(facts, "recommended_product") or _val(facts, "product_interest") or product_hint
    keys = ["state", "product_interest", "existing_coverage", "recommended_product", "beneficiary",
            "beneficiary_relationship", "beneficiary_birthday", "billing_mode"]
    if product == "annuity":
        keys += ["annuity_premium"] + BI_KEYS + ["best_interest_worksheet"]
    else:
        keys += ["recommended_amount"]
    if _val(facts, "existing_coverage") in ("yes", "unknown", ""):
        keys += ["existing_coverage_detail", "replacing"]
    if _val(facts, "replacing") == "yes":
        keys += ["exchange_1035"]
    return keys


PREFLIGHT_LAST_LINES = (
    "This checks the fact finder only; the carrier's own forms and guides decide what the application needs, and "
    "a complete checklist isn't the carrier's acceptance. The carrier decides after underwriting.",
    "Signing, submitting, binding and paying stay with you and the client.")


def preflight(data_dir, which: str, now: Optional[datetime] = None, product: str = "") -> Dict[str, object]:
    """What the application still needs from the fact finder, who fixes each part, and the application gates
    as a dry run. Read-only: the record keeps every correction and dispute, so running it again gives the same
    list until the agent changes the facts."""
    hh = household_dir(data_dir, which)
    hh_data = households.load_household(hh)
    front_hh = hh_data["household"]
    rec = read_record(hh)
    facts = rec["facts"]
    if rec["exists"] and not rec["readable"]:
        return {"result": "not_ready", "ready_for_application": False, "readable": False,
                "household_id": str(front_hh.get("household_id") or ""), "product_type": "",
                "missing": [], "disputed": [], "unconfirmed": [],
                "application_check": {"result": "", "reasons": []}, "case": {},
                "say": ["Not ready for the application: I can't read their fact finder safely (it may have been "
                        "edited by hand, caught in a sync conflict, or made by a newer version), so I can't say "
                        "what the application still needs. Have a look at it, then run this again.",
                        PREFLIGHT_LAST_LINES[0], PREFLIGHT_LAST_LINES[1]]}
    missing, disputed, unconfirmed = [], [], []
    hint = ""
    if product:
        hint = _clean_value("product_interest", product)
        hint = "" if hint == "unknown" else hint
    for key in required_keys(facts, hint):
        f = facts.get(key) or {}
        label, _kind, owner, ask = FACTS[key]
        if f.get("status") == "disputed":
            disputed.append({"key": key, "label": label, "value": f.get("value"), "source": f.get("source"),
                             "updated": f.get("updated"), "other_value": f.get("other_value"),
                             "other_source": f.get("other_source"), "other_updated": f.get("other_updated"),
                             "owner": "you, with the client: two sources disagree"})
        elif f.get("value", "") in ("", "unknown"):
            missing.append({"key": key, "label": label, "owner": _OWNER_WORDS[owner], "ask": ask,
                            "asked_unknown": f.get("value") == "unknown"})
        elif key == "best_interest_worksheet" and f.get("value") != "done":
            missing.append({"key": key, "label": label + " finished and reviewed", "owner": _OWNER_WORDS[owner],
                            "ask": ask, "asked_unknown": False})
        elif f.get("status") != "confirmed":
            # reported (notes, a form, someone else) or a status this tool doesn't know: not settled until the
            # agent checks it with the client, the same answer the shared reader gives ("settled": False)
            unconfirmed.append({"key": key, "label": label, "value": f.get("value"), "source": f.get("source"),
                                "updated": f.get("updated"), "status": f.get("status", ""),
                                "owner": "you, with the client: check it with them"})
    product = _val(facts, "recommended_product") or _val(facts, "product_interest") or hint
    case = {
        "action": "preflight",
        "household_id": str(front_hh.get("household_id") or ""),
        "person_id": str(rec["front"].get("person_id") or front_hh.get("primary_person_id") or ""),
        "product_type": product,
        "state": _val(facts, "state") or str(front_hh.get("state") or ""),
        "existing_coverage": _val(facts, "existing_coverage") if _val(facts, "existing_coverage") in YESNO else "",
        "replacing": _val(facts, "replacing") if _val(facts, "replacing") in YESNO else "",
        "exchange_1035": _val(facts, "exchange_1035") if _val(facts, "exchange_1035") in YESNO else "",
        "best_interest_worksheet_done": _val(facts, "best_interest_worksheet") == "done",
    }
    case = {k: v for k, v in case.items() if v not in ("", None) or k == "best_interest_worksheet_done"}
    from .compliance import engine
    check = engine.check_application(dict(case), data_dir=data_dir, now=now, dry_run=True)
    reasons = [{"code": r.get("code"), "severity": r.get("severity"), "message": r.get("message"),
                "fix": r.get("fix", "")} for r in list(check.get("reasons", [])) + list(check.get("notes", []))]
    blocked = [r for r in reasons if r["severity"] == "blocked"]
    ready = not missing and not disputed and not unconfirmed and not blocked
    say, items = [], []
    for m in missing:
        items.append("%s: %s. %s: \"%s\"" % (_cap(m["label"]), "asked, they didn't know" if m["asked_unknown"]
                                             else "missing", _cap(m["owner"]), m["ask"]))
    for d in disputed:
        items.append("%s: %s from %s%s, and %s from %s%s. Yours to settle with the client." % (
            _cap(d["label"]), shown(d["key"], d["value"]), d["source"] or "an earlier note", _on(d["updated"]),
            shown(d["key"], d["other_value"]), d["other_source"] or "a later note", _on(d["other_updated"])))
    for u in unconfirmed:
        if u["status"] == "reported":
            items.append("%s: %s, from %s%s, not yet checked with the client." % (
                _cap(u["label"]), shown(u["key"], u["value"]), u["source"] or "notes", _on(u["updated"])))
        else:
            items.append("%s: %s, but its status on file isn't one I know; check it with the client." % (
                _cap(u["label"]), shown(u["key"], u["value"])))
    for r in blocked:
        items.append(("Application check: %s %s" % (r["message"] or "", r["fix"] or "")).strip())
    state_f = facts.get("state") or {}
    if state_f.get("status") == "disputed":
        bad = _unlicensed(data_dir, [state_f.get("value"), state_f.get("other_value")],
                          records.agent_today(data_dir, now))
        items.append("Their state is in dispute, so the application check ran on the state in their client file "
                     "(%s)%s." % (case.get("state") or "none on file",
                                  "; you aren't licensed in %s, so settle this before anything else" % _join(bad)
                                  if bad else ""))
    elif state_f.get("value") == "unknown":
        items.append("Their state is unknown, so the application check ran on the state in their client file (%s)."
                     % (case.get("state") or "none on file"))
    if not rec["exists"]:
        say.append("There's no fact finder on file for them yet, so everything below is still to ask.")
    if ready:
        say.append("Ready to hand to the application helper: nothing in the fact finder is missing or in dispute. "
                   "It builds the packet and fills the e-app from this fact finder; I don't open the carrier's "
                   "portal or the e-app.")
    else:
        bits = []
        if missing:
            bits.append("%d missing" % len(missing))
        if disputed:
            bits.append("%d in dispute" % len(disputed))
        if unconfirmed:
            bits.append("%d to check with the client" % len(unconfirmed))
        if blocked:
            bits.append("%d blocked by the application check" % len(blocked))
        say.append("Not ready for the application yet: %s." % ", ".join(bits))
        say.extend(items)
        say.append("Once these are settled, the application helper takes it from here: it builds the packet and "
                   "fills the e-app from this fact finder, so nothing gets retyped. I don't open the carrier's "
                   "portal or the e-app.")
    say.extend(PREFLIGHT_LAST_LINES)
    return {"result": "ready" if ready else "not_ready", "ready_for_application": ready,
            "household_id": case.get("household_id", ""), "product_type": product,
            "missing": missing, "disputed": disputed, "unconfirmed": unconfirmed,
            "application_check": {"result": check.get("result"), "reasons": reasons},
            "case": case, "say": say}
