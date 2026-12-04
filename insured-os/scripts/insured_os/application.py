"""The application helper's record logic (OP10, contract C01 and C04): a source-backed preflight before any
watched e-app work, the case packet it keeps, corrections that survive the next run, and the e-app plan
case-runner works from.

What it never does, by design: sign, submit, bind or pay; mark anything accepted by a carrier; invent a
missing answer; store a portal password, a Social Security number, bank details, an ID number or a health
answer. Those belong to the agent, the client and the carrier's own e-app fields.

Files (all in the agent's data folder, never the plugin):
- `cases/<case_id>.md`: the case (case-tracker's format). `case_start` makes one for a new application with
  `status: preparing` when there isn't one yet.
- `cases/<case_id>-packet.md`: the packet. Readable tables for the agent, plus one fenced `packet-state`
  JSON block this module reads back (corrections, when each open item was first seen, the last preflight).
- `clients/<household>/household.md` and, when needs-analysis has written one, `clients/<household>/
  fact-finder.md`: where the facts come from. `health_notes` is never read.
- `carriers/catalog.jsonl`: the shared carrier catalog, read through `application_sources` (case-tracker's
  `carriers` module owns it).
- `logs/compliance-log.csv`: read only, to find the application check for this case.

Standard library only, Python 3.9+.
"""

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import application_sources as catalog
from . import households, paths, records

CHECKLIST_FILE = Path(__file__).resolve().with_name("application_checklist.json")

NEVER_LINE = ("A clean checklist is yours to work from, not the carrier's acceptance. Nothing has been signed or "
              "submitted: you and your client do those in the carrier's online application.")

PRIVATE_MARK = "(kept out: looks private)"
# Answers the checklist and the application check use that are never typed into a carrier's form.
CHECKLIST_ONLY = {"best_interest_worksheet_done"}

# Words case-runner stops before. Mirrors the e-app hook's list (scripts/hooks/pre_eapp_action.py), which is
# the hard stop; this list is what the plan tells the agent.
STOP_BEFORE = ["sign", "e-sign", "signature", "submit", "bind", "authorize", "pay", "payment", "purchase",
               "place order", "finalize", "transmit", "send to carrier", "lock and sign", "approve", "I agree",
               "accept and continue", "lock", "attest", "certify"]

PRIVATE_FIELDS = {
    "ssn", "social_security", "social_security_number", "tax_id", "tin", "itin",
    "bank_account", "account_number", "routing_number", "bank", "bank_name", "card_number",
    "drivers_license", "driver_license", "license_number_id", "passport", "id_number", "id_document",
    "health", "health_answers", "health_notes", "medications", "medical", "conditions", "diagnosis",
    "doctor", "physician", "height", "weight", "tobacco", "underwriting", "portal_password", "password",
}

_SSN = re.compile(r"\b\d{3}[- ]?\d{2}[- ]?\d{4}\b")
_LONG_DIGITS = re.compile(r"\d[\d -]{5,}\d")          # 7 or more digits: an account, ID or policy number
_POLICY_NO = re.compile(r"\b[A-Za-z]{1,5}-?\d{5,}\b")   # FM-77031846, POL123456
_HEALTH = re.compile(r"\b(diabet\w*|cancer|heart|blood pressure|hypertension|stroke|copd|asthma|depress\w*|"
                     r"anxiety|medication\w*|lisinopril|metformin|insulin|surgery|diagnos\w*|a1c|cholesterol|"
                     r"pregnan\w*|hiv|hepatitis|kidney|liver|seizure|bipolar|tobacco|smok\w*|nicotine|"
                     r"dui|felony|aps|underwrit\w*|chemo\w*|dialysis|tumou?r\w*|apnea|cpap|pacemaker|oxygen|"
                     r"sclerosis|remission|oncolog\w*|cardi\w*|pulmonar\w*|transplant|alzheimer\w*|dementia|"
                     r"parkinson\w*|opioid\w*|rehab|alcohol\w*|prescri\w*|hospital\w*|disab\w*|weight|height|"
                     r"bmi|arrest\w*|convict\w*|probation)\b", re.I)
_HEDGE = re.compile(r"^\s*(probably|maybe|perhaps|possibly|likely|i think|i guess|i believe|about|around|"
                    r"roughly|not sure)\b", re.I)

# What each field may hold. A value that doesn't have its field's shape is never kept: it's an item to
# settle, shown blank. The health word list and the number patterns are a second net on top.
_NAME = re.compile(r"^[^\W\d_][^\W\d_ .'-]*(?:[ .'-]+[^\W\d_]+)*\.?$")
_AMOUNT = re.compile(r"^\$?\s?\d{1,3}(?:,?\d{3})*(?:\.\d{1,2})?\s?[kKmM]?$")
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})$")
_DAY = re.compile(r"^(?:[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?$")
_STATE2 = re.compile(r"^[A-Za-z]{2}$")
_SHORT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '&/().+-]{0,59}$")
YESNO_FIELDS = {"existing_coverage", "replacing", "exchange_1035", "best_interest_worksheet_done"}
AMOUNT_FIELDS = {"face_amount", "premium_amount", "existing_coverage_amount"}
NAME_FIELDS = {"insured_name", "owner_name", "payor_name", "beneficiary_name"}
DATE_FIELDS = {"insured_dob", "beneficiary_dob"}
LIST_FIELDS = {
    "billing_mode": {"annual", "semi_annual", "quarterly", "monthly", "monthly_eft", "monthly_direct"},
    "payment_method": {"bank_draft", "eft", "ach", "pac", "direct_bill", "paper_bill", "check", "credit_card",
                       "debit_card", "list_bill", "payroll_deduction", "card"},
    "funding_source": {"cash", "savings", "checking", "cd", "1035_exchange", "rollover", "ira", "roth_ira",
                       "401k", "403b", "qualified", "non_qualified", "brokerage", "other"},
    "beneficiary_type": {"primary", "contingent"},
}


def _snake(value) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _s(value).lower()).strip("_")


def shape_ok(field: str, value) -> bool:
    """Does the value have the shape its field holds (yes/no, an amount, a date, a name, a known list)?"""
    f = _s(field).lower()
    if isinstance(value, bool):
        return f in YESNO_FIELDS
    v = _s(value)
    if f in YESNO_FIELDS:
        return v.lower() in ("yes", "no", "y", "n", "true", "false", "unknown")
    if f in AMOUNT_FIELDS:
        return bool(_AMOUNT.match(v))
    if f in DATE_FIELDS:
        return bool(_DATE.match(v))
    if f in NAME_FIELDS:
        return bool(_NAME.match(v)) and len(v) <= 80
    if f == "insured_state":
        return bool(_STATE2.match(v))
    if f == "draft_day":
        return bool(_DAY.match(v))
    if f == "beneficiary_share":
        return bool(re.match(r"^\d{1,3}(\.\d+)?%?$", v))
    if f == "beneficiary_relationship":
        return bool(re.match(r"^[A-Za-z][A-Za-z -]{0,30}$", v))
    if f in LIST_FIELDS:
        n = _snake(v)
        if f == "billing_mode":
            from . import application_sources
            n = application_sources.norm_value("billing_mode", v)
        if f == "payment_method":
            n = re.sub(r"^monthly_", "", n)
            n = {"bank_draft_eft": "bank_draft", "automatic_bank_draft": "bank_draft", "bank_draft_monthly": "bank_draft",
                 "direct_billing": "direct_bill", "paper_billing": "paper_bill"}.get(n, n)
        return n in LIST_FIELDS[f]
    return bool(_SHORT.match(v))


def private_problem(field: str, value) -> str:
    """Why a field or value can't be kept in the packet, or '' when it can."""
    if is_private_field(field):
        return ("That item (%s) is private: it goes only into the carrier's online application field that asks "
                "for it (or the client's private record), never into the packet." % label_of(field))
    f = _s(field).lower()
    if f == "beneficiaries" and isinstance(value, list):
        for b in value:
            if not isinstance(b, dict):
                return "That beneficiary list isn't in a shape I can check. Give each beneficiary's details plainly."
            for k in ("name", "relationship", "share", "type", "dob"):
                if not _blank(b.get(k)):
                    p = private_problem("beneficiary_" + k, b.get(k))
                    if p:
                        return p
        return ""
    text = json.dumps(value) if isinstance(value, (list, dict)) else _s(value)
    if _HEALTH.search(text):
        return ("That reads like a health or underwriting detail. Health answers go only into the carrier's "
                "online application (or the client's private record), never into the packet.")
    scan = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", "", text)
    if f not in AMOUNT_FIELDS and (_SSN.search(scan) or _LONG_DIGITS.search(scan) or _POLICY_NO.search(scan)):
        return ("That looks like a Social Security, account, ID or policy number. Those go only into the "
                "carrier's online application, never into the packet.")
    if f and f != "source" and not shape_ok(f, value):
        return ("That isn't a plain %s. Give just the answer (for example %s); anything else stays out of the "
                "packet." % (label_of(f), _EXAMPLES.get(f, "a short plain answer")))
    return ""


def source_problem(text) -> str:
    """Where-it-came-from text is free text, so it gets the private-number and health checks."""
    return private_problem("source", text)


_EXAMPLES = {"existing_coverage": "yes or no", "replacing": "yes or no", "exchange_1035": "yes or no",
             "best_interest_worksheet_done": "yes or no", "face_amount": "500000", "premium_amount": "25000",
             "existing_coverage_amount": "50000", "insured_dob": "1984-03-02", "beneficiary_dob": "1982-06-11",
             "insured_name": "a name", "owner_name": "a name", "payor_name": "a name", "beneficiary_name": "a name",
             "billing_mode": "monthly, quarterly, semi-annual or annual", "payment_method": "bank draft or direct bill",
             "insured_state": "PA", "draft_day": "15", "funding_source": "savings, rollover or 1035 exchange"}


class ApplicationError(Exception):
    """Something the agent can fix. The message is plain words."""


def _s(value) -> str:
    return "" if value is None else str(value).strip()


def _blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return _s(value) == "" or _s(value).lower() in ("unknown", "?", "tbd", "n/a")


def load_checklist() -> Dict[str, object]:
    return json.loads(CHECKLIST_FILE.read_text(encoding="utf-8"))


def label_of(field: str, checklist: Optional[Dict[str, object]] = None) -> str:
    cl = checklist or load_checklist()
    return (cl.get("labels") or {}).get(field) or field.replace("_", " ")


def is_private_field(field: str) -> bool:
    f = _s(field).lower()
    return f in PRIVATE_FIELDS or any(f.startswith(p + "_") for p in ("health", "medical", "ssn", "bank"))


# ---------------------------------------------------------------- facts


def _norm(field: str, value):
    if field == "beneficiaries":
        return json.dumps(value, sort_keys=True) if isinstance(value, list) else _s(value)
    if field in ("existing_coverage", "replacing"):
        return yes_no(value)
    return catalog.norm_value(field, value)


def yes_no(value) -> str:
    s = _s(value).lower()
    if s in ("true", "yes", "y", "1"):
        return "yes"
    if s in ("false", "no", "n", "0", "none"):
        return "no"
    return ""


def _observations(facts: Dict[str, object]) -> Dict[str, List[Dict[str, object]]]:
    """facts may map a field to a plain value, {"value", "source"}, or a list of those (several sources)."""
    out: Dict[str, List[Dict[str, object]]] = {}
    for field, raw in (facts or {}).items():
        field = _s(field).lower()
        if is_private_field(field):
            continue
        items = raw if (isinstance(raw, list) and field != "beneficiaries") else [raw]
        if field == "beneficiaries" and isinstance(raw, list) and raw and isinstance(raw[0], dict) and "value" in raw[0]:
            items = raw
        for it in items:
            if isinstance(it, dict) and "value" in it:
                src = _s(it.get("source")) or "the case facts"
                if source_problem(src):
                    # Where-it-came-from text is shown and saved, so a private detail in it is never kept.
                    src = "fact finder" if src.startswith("fact finder") else "a file on record"
                obs = {"value": it.get("value"), "source": src}
                for flag in ("unconfirmed", "private", "weak"):
                    if it.get(flag):
                        obs[flag] = True
            else:
                obs = {"value": it, "source": "the case facts"}
            if not _blank(obs["value"]):
                out.setdefault(field, []).append(obs)
    return out


def _settle(field: str, obs: List[Dict[str, object]], correction: Optional[Dict[str, object]]):
    """(value, source, disputed_values). A correction wins over the files unless a file now says something
    that is neither the correction nor what the correction replaced (newer information disagrees)."""
    distinct: Dict[str, Dict[str, object]] = {}
    for o in obs:
        distinct.setdefault(_norm(field, o["value"]), o)
    if correction is not None:
        cval = _norm(field, correction.get("value"))
        replaced = set(_norm(field, v) for v in (correction.get("replaced_values") or []))
        newer = [o for k, o in distinct.items() if k != cval and k not in replaced]
        if newer:
            return None, None, [{"value": correction.get("value"), "source": "your correction (%s, %s)" % (
                _s(correction.get("source")), _s(correction.get("at"))[:10])}] + newer
        return correction.get("value"), "your correction (%s)" % _s(correction.get("source")), []
    if not distinct:
        return None, None, []
    if len(distinct) > 1:
        return None, None, list(distinct.values())
    o = next(iter(distinct.values()))
    return o["value"], o["source"], []


def _show(value) -> str:
    if isinstance(value, list):
        return "; ".join(_bene_words(b) for b in value if isinstance(b, dict))
    return _s(value)


def _bene_words(b: Dict[str, object]) -> str:
    parts = [_s(b.get("name")) or "(no name)"]
    if _s(b.get("relationship")):
        parts.append(_s(b.get("relationship")))
    if _s(b.get("share")):
        parts.append("%s%%" % _s(b.get("share")).rstrip("%"))
    if _s(b.get("type")):
        parts.append(_s(b.get("type")))
    return ", ".join(parts)


# ---------------------------------------------------------------- the preflight


def preflight(case: Dict[str, object], facts: Dict[str, object], sources: Optional[List[Dict[str, object]]] = None,
              corrections: Optional[Dict[str, Dict[str, object]]] = None,
              first_seen: Optional[Dict[str, str]] = None, today: Optional[date] = None) -> Dict[str, object]:
    """Pure: compare one case's facts with the general checklist and the carrier material in scope.

    Returns missing items, items to settle (two sources disagree), facts flagged against cited material,
    forms to remember, the source coverage and the lines the reply says. Nothing here decides an application
    is complete or accepted, and nothing here can permit a sign, submit, bind or payment step."""
    today = today or date.today()
    cl = load_checklist()
    corrections = corrections or {}
    first_seen = dict(first_seen or {})
    sources = sources or []
    product = _s(case.get("product_type")).lower() or "life"
    obs = _observations(facts)
    for field in corrections:
        obs.setdefault(field, [])

    values: Dict[str, object] = {}
    on_file: List[Dict[str, object]] = []
    disputed: List[Dict[str, object]] = []
    for field in sorted(obs):
        for o in obs[field]:
            if not o.get("private") and private_problem(field, o["value"]):
                o["private"] = True
                o["value"] = PRIVATE_MARK
        if corrections.get(field) is None and any(o.get("private") for o in obs[field]):
            where = sorted({_s(o["source"]) for o in obs[field] if o.get("private")})
            disputed.append({"field": field, "label": label_of(field, cl), "kind": "private_value",
                             "owner": "agent (check the note)", "values": [],
                             "fix": "What's on file for the %s in the %s isn't a plain answer or looks private, so "
                                    "it stays out of the packet. Tell me the plain answer and where it came "
                                    "from." % (label_of(field, cl), " and ".join(where))})
            continue
        obs[field] = [o for o in obs[field] if not o.get("private")]
        if any(o.get("weak") for o in obs[field]) and any(not o.get("weak") for o in obs[field]):
            obs[field] = [o for o in obs[field] if not o.get("weak")]  # a default never outvotes a real answer
        val, src, dispute = _settle(field, obs[field], corrections.get(field))
        if dispute:
            disputed.append({"field": field, "label": label_of(field, cl), "kind": "facts_disagree",
                             "owner": "agent (confirm with the client)",
                             "values": [{"value": _show(d["value"]), "source": d["source"]} for d in dispute],
                             "fix": "Confirm the right %s with your client, then tell me and I'll record it with "
                                    "where it came from." % label_of(field, cl)})
        elif val is not None and corrections.get(field) is None and all(
                o.get("unconfirmed") for o in obs[field] if _norm(field, o["value"]) == _norm(field, val)):
            # Only what the client reported, never confirmed: not ready, and never used as the answer.
            disputed.append({"field": field, "label": label_of(field, cl), "kind": "not_confirmed",
                             "owner": "agent (confirm with the client)",
                             "values": [{"value": _show(val), "source": src}],
                             "fix": "This was reported but never confirmed. Check it with your client and tell me; "
                                    "I'll record it with where it came from."})
        elif val is not None:
            values[field] = val
            shown = yes_no(val) if field in ("existing_coverage", "replacing") else _show(val)
            on_file.append({"field": field, "label": label_of(field, cl), "value": shown, "source": src})

    # A household file's "replacement: no" is often just a default: it never settles replacement on its own
    # when existing coverage is yes or not known.
    if (corrections.get("replacing") is None and "replacing" in values
            and yes_no(values.get("existing_coverage")) != "no"
            and all(o.get("weak") for o in obs.get("replacing", []))):
        values.pop("replacing")
        on_file = [o for o in on_file if o["field"] != "replacing"]

    # Which fields are required: the general checklist, then any reviewed or unreviewed material in scope.
    required: List[Tuple[str, str]] = [(f, "general") for f in cl["general"]]
    required += [(f, "general") for f in (cl.get("by_product") or {}).get(product, [])]
    live = [s for s in sources if s.get("state") in catalog.LIVE_STATES]
    for src in live:
        for fact in src.get("facts") or []:
            if fact.get("required"):
                required.append((fact["field"], src["source_id"]))
    by_id = {s["source_id"]: s for s in sources}

    missing: List[Dict[str, object]] = []
    seen_req = set()
    disputed_fields = {d["field"] for d in disputed}
    for field, origin in required:
        if field in seen_req or field in disputed_fields:
            continue
        seen_req.add(field)
        if field == "replacing" and values.get("existing_coverage") is not None and yes_no(values.get("existing_coverage")) == "no":
            continue
        if field.startswith("beneficiary_"):
            continue  # checked per beneficiary below
        if _blank(values.get(field)):
            missing.append(_missing_item(field, origin, by_id, cl))

    # Beneficiaries: each needs the details the checklist (or the carrier's material) asks for.
    benes = values.get("beneficiaries")
    bene_fields = [f for f in cl.get("beneficiary_fields", [])]
    bene_fields += [f for f, o in required if f.startswith("beneficiary_") and f not in bene_fields]
    if isinstance(benes, list) and benes:
        for i, b in enumerate(benes, 1):
            b = b if isinstance(b, dict) else {}
            who = _s(b.get("name")) or "beneficiary %d" % i
            for f in bene_fields:
                key = f[len("beneficiary_"):]
                if _blank(b.get(key)):
                    origin = next((o for ff, o in required if ff == f and o != "general"), "general")
                    item = _missing_item(f, origin, by_id, cl)
                    item["label"] = "%s (%s)" % (item["label"], who)
                    item["field"] = "%s:%d" % (f, i)
                    missing.append(item)
        for kind in ("primary", "contingent"):
            shares = [b for b in benes if isinstance(b, dict) and _s(b.get("type") or "primary").lower() == kind]
            if shares and all(_s(b.get("share")) for b in shares):
                try:
                    total = sum(float(_s(b.get("share")).rstrip("%")) for b in shares)
                except ValueError:
                    total = -1
                if abs(total - 100) > 0.01:
                    disputed.append({"field": "beneficiary_shares_%s" % kind, "kind": "shares_total",
                                     "label": "%s beneficiary shares" % kind, "owner": "agent (confirm with the client)",
                                     "values": [{"value": "adds up to %s%%" % ("%g" % total if total >= 0 else "?"),
                                                 "source": "the beneficiary list"}],
                                     "fix": "The %s shares need to add up to 100%%. Check with your client." % kind})

    # Facts against the carrier's own material.
    flagged: List[Dict[str, object]] = []
    source_conflicts = catalog.conflicts(sources)
    conflict_fields = {c["field"] for c in source_conflicts}
    for c in source_conflicts:
        disputed.append({"field": "source:" + c["field"], "kind": "sources_disagree",
                         "label": "what the carrier's material says about %s" % label_of(c["field"], cl),
                         "owner": "agent (check with the carrier, then mark the right guide reviewed)",
                         "values": [{"value": ", ".join(x["allowed"] or []) or "(not stated)",
                                     "source": "%s, %s, %s" % (x["title"], x["where"], catalog.STATE_WORDS[x["state"]])}
                                    for x in c["sources"]],
                         "fix": "Two versions of the carrier's material disagree. I won't pick one: check which is "
                                "current with the carrier, mark that one reviewed (and the one it replaces), and I'll "
                                "run the checklist again."})
    for src in live:
        for fact in src.get("facts") or []:
            field = fact["field"]
            if "allowed" not in fact or field in conflict_fields or _blank(values.get(field)):
                continue
            have = catalog.norm_value(field, values.get(field))
            allowed = list(fact.get("allowed") or [])
            if have in allowed:
                continue
            qualified = [a for a in allowed if a.startswith(have + "_")]
            if qualified:
                # The carrier lists only a qualified mode (monthly_eft): plain "monthly" is fine when the
                # payment method says bank draft, a question when it's unknown, a flag otherwise.
                pay = catalog.norm_value("payment_method", values.get("payment_method"))
                if any(a.endswith("_eft") for a in qualified) and re.search(r"bank|draft|eft|ach|pac", pay):
                    continue
                if _blank(values.get("payment_method")):
                    disputed.append({"field": field, "label": label_of(field, cl), "kind": "needs_detail",
                                     "owner": "agent (confirm with the client)",
                                     "values": [{"value": _show(values.get(field)), "source": "on file"},
                                                {"value": ", ".join(catalog.words(a) for a in qualified),
                                                 "source": "%s, %s" % (catalog.describe(src), fact.get("where"))}],
                                     "fix": "The carrier's material lists %s, not plain %s. Check how your client "
                                            "will pay (bank draft or not) and tell me." % (
                                                " or ".join(catalog.words(a) for a in qualified),
                                                _show(values.get(field)))})
                    continue
            flagged.append({"field": field, "label": label_of(field, cl), "value": _show(values.get(field)),
                            "allowed": fact.get("allowed"), "source_id": src["source_id"],
                            "cited": "%s, %s" % (catalog.describe(src), fact.get("where")),
                            "source_state": src["state"], "owner": "agent (confirm with the client)",
                            "line": "%s %s isn't on the list in %s, %s: it allows %s.%s" % (
                                label_of(field, cl).capitalize(), _show(values.get(field)), catalog.describe(src),
                                fact.get("where"), ", ".join(catalog.words(a) for a in allowed),
                                "" if src["state"] == "current" else
                                " That material is %s, so check it too." % catalog.STATE_WORDS[src["state"]])})

    forms: List[str] = []
    ex1035 = yes_no(values.get("exchange_1035"))
    if ex1035 == "yes" and yes_no(values.get("existing_coverage")) == "no":
        disputed.append({"field": "exchange_1035", "label": label_of("exchange_1035", cl), "kind": "facts_disagree",
                         "owner": "agent (confirm with the client)",
                         "values": [{"value": "1035 exchange: yes", "source": "on file"},
                                    {"value": "existing coverage: no", "source": "on file"}],
                         "fix": "A 1035 exchange moves money from a policy or annuity they have now, but the file "
                                "says they have none. Check with your client and tell me which is right."})
    if ex1035 == "yes" or yes_no(values.get("replacing")) == "yes" or (
            yes_no(values.get("existing_coverage")) == "yes" and yes_no(values.get("replacing")) == ""):
        forms.append("The state replacement notice and the carrier's replacement form (a 1035 exchange or "
                     "existing coverage being replaced counts; treat it as a replacement until your client "
                     "confirms it isn't).")
    if product == "annuity":
        forms.append("The annuity best-interest worksheet and disclosure, finished before the online application.")

    # Source coverage: only reviewed, current material can confirm anything.
    states = [s.get("state") for s in sources]
    if source_conflicts:
        coverage = "conflict"
    elif "current" in states:
        coverage = "confirmed"
    elif sources:
        coverage = "unverified"
    else:
        coverage = "none"

    for item in missing + disputed + flagged:
        key = item["field"]
        first_seen.setdefault(key, today.isoformat())
        item["open_since"] = first_seen[key]
    open_keys = {i["field"] for i in missing + disputed + flagged}
    first_seen = {k: v for k, v in first_seen.items() if k in open_keys}

    status = "gaps" if (missing or disputed or flagged) else "no_gaps_found"
    say = ([_summary_line(case, missing, disputed, flagged, _s(values.get("insured_name"))),
           _coverage_line(case, coverage, sources)] + catalog.upcoming(sources) + [NEVER_LINE])
    return {
        "case_id": _s(case.get("case_id")),
        "checklist_status": status,
        "source_coverage": coverage,
        "complete_for_carrier": status == "no_gaps_found" and coverage == "confirmed",
        "carrier_accepted": False,
        "may_sign_or_submit": False,
        "missing": missing,
        "to_settle": disputed,
        "flagged": flagged,
        "forms_to_remember": forms,
        "on_file": on_file,
        "agent_enters_in_eapp": list(cl.get("agent_enters") or []),
        "sources": catalog.list_text_free(sources),
        "first_seen": first_seen,
        "counts": {"missing": len(missing), "to_settle": len(disputed), "flagged": len(flagged)},
        "say": say,
    }


def _missing_item(field: str, origin: str, by_id: Dict[str, Dict[str, object]], cl) -> Dict[str, object]:
    owner = (cl.get("owners") or {}).get(field.split(":")[0]) or "agent (ask the client)"
    item = {"field": field, "label": label_of(field, cl), "owner": owner,
            "why": "on the general application checklist" if origin == "general" else "",
            "fix": "Ask your client and tell me; I'll record it with where it came from. I won't fill it in myself."}
    if origin != "general" and origin in by_id:
        src = by_id[origin]
        fact = next((f for f in src.get("facts") or [] if f.get("field") == field), {})
        item["why"] = "required by %s, %s" % (catalog.describe(src), fact.get("where") or "")
        item["source_id"] = origin
    return item


def _summary_line(case, missing, disputed, flagged, name: str = "") -> str:
    who = ("%s's application" % name) if name else "this application"
    if not (missing or disputed or flagged):
        return "Checklist for %s: nothing missing or in question." % who
    bits = []
    if missing:
        bits.append("%d missing" % len(missing))
    if disputed:
        bits.append("%d to settle" % len(disputed))
    if flagged:
        bits.append("%d flagged against the carrier's material" % len(flagged))
    return "Checklist for %s: %s." % (who, ", ".join(bits))


def _coverage_line(case, coverage, sources) -> str:
    what = " ".join(x for x in (_s(case.get("carrier")), _s(case.get("product_name")) or _s(case.get("product_type"))) if x)
    st = _s(case.get("state"))
    where = (" in %s" % st) if st else ""
    if coverage == "none":
        return ("There's no carrier material on file for %s%s, so this used the general checklist only. It can't "
                "tell you the application is complete for this carrier." % (what or "this carrier", where))
    if coverage == "conflict":
        return ("Two versions of the carrier's material disagree, so I can't confirm anything from them until "
                "someone checks with the carrier which one is current.")
    if coverage == "unverified":
        words = sorted({catalog.STATE_WORDS[s["state"]] for s in sources})
        return ("The carrier material on file is %s, so it can't confirm the application is complete. A person "
                "needs to review it against the carrier's current version first." % " or ".join(words))
    cur = [s for s in sources if s.get("state") == "current"]
    s = cur[-1]
    return "Checked against %s, reviewed by %s on %s." % (catalog.describe(s), _s(s.get("reviewed_by")),
                                                          _s(s.get("reviewed_on")))


# ---------------------------------------------------------------- the data folder


def case_path(data_dir, case_id: str) -> Path:
    cid = _s(case_id)
    if not cid or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", cid):
        raise ApplicationError("That case id can't be used as a file name. Use letters, numbers and dashes.")
    return Path(data_dir) / "cases" / ("%s.md" % cid)


def packet_path(data_dir, case_id: str) -> Path:
    return case_path(data_dir, case_id).with_name("%s-packet.md" % _s(case_id))


def read_case(data_dir, case_id: str) -> Dict[str, object]:
    p = case_path(data_dir, case_id)
    if not p.is_file():
        raise ApplicationError("There's no case %s on file yet. Start one for the application first." % case_id)
    return records.read_frontmatter(p)


# Short reasons for the one-sentence "Blocked:" line, by the application check's code. Anything not listed
# uses the first clause of the check's own message.
BLOCK_REASONS = {
    "BI_WORKSHEET_MISSING": "the annuity best-interest worksheet isn't finished with your client",
    "ANNUITY_TRAINING": "your annuity best-interest training date isn't on file or isn't current",
    "NOT_LICENSED_IN_STATE": "you aren't licensed in your client's state",
    "LICENSED_STATES_UNKNOWN": "your licensed states aren't on file",
    "SECURITIES_LICENSE": "this product needs a securities license that isn't on file",
    "STATE_ANNUITY_RULE": "your client's state has an annuity rule this application doesn't meet yet",
    "AGENT_ONLY_ACTION": "signing, submitting and paying are yours and your client's to do",
    "UNKNOWN_STATE": "your client's state isn't known",
    "UNKNOWN_PRODUCT": "the product type isn't known",
    "RECORDS_DIFFER": "your records disagree about this client",
    "LOG_FAILED": "the check couldn't be saved",
}


def _first_clause(text: str) -> str:
    """The first clause of the check's own message, only when it holds nothing private; a name keeps its
    capital (only a plain opening word like "A" or "The" is lower-cased)."""
    t = _s(text).split(". ")[0].split(": ")[0].rstrip(".")
    if not t or source_problem(t):
        return ""
    first = t.split(" ", 1)[0]
    if first in ("A", "An", "The", "This", "That", "There", "It", "Your", "No"):
        t = first.lower() + t[len(first):]
    return t


def check_line(check: Dict[str, object]) -> Dict[str, object]:
    """The one sentence the reply opens with when the application check blocks: "Blocked:" and every blocking
    reason, in that same sentence. Built here so the reply can quote it and never drift."""
    result = _s(check.get("result")).lower()
    reasons = [r for r in (check.get("reasons") or []) if _s(r.get("severity")).lower() == "blocked"]
    if result != "blocked":
        return {"result": result or "unknown", "blocked_line": ""}
    parts = []
    for r in reasons:
        why = BLOCK_REASONS.get(_s(r.get("code"))) or _first_clause(r.get("message"))
        if why and why not in parts:
            parts.append(why)
    if not parts:
        parts = ["the application check didn't pass"]
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return {"result": "blocked", "codes": [_s(r.get("code")) for r in reasons],
            "blocked_line": "Blocked: %s, so nothing goes into the online application yet." % joined}


def _zone_of(data_dir):
    return records._zone(records.agent_zone_name(data_dir)) if data_dir else None


def _aware(now: Optional[datetime], data_dir=None) -> datetime:
    """now as an aware UTC time: a naive one is read in the agent's time zone (their profile), like --now."""
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return records.parse_now(now.isoformat(), _zone_of(data_dir))
    return now.astimezone(timezone.utc)


def _instant(value, data_dir=None) -> Optional[datetime]:
    """A logged time as an aware UTC time (a time with no zone is the agent's own)."""
    if not _s(value):
        return None
    return records.to_instant(_s(value), _zone_of(data_dir))


def case_start(data_dir, household: str, carrier: str, product_type: str, product_name: str = "",
               state: str = "", case_id: str = "", today: Optional[date] = None, insured_person_id: str = "",
               policy_id: str = "") -> Dict[str, object]:
    """Make the case file for a new application (status preparing). An existing case is never overwritten."""
    today = today or date.today()
    hh_dir = households.find_household(data_dir, household)
    hh = households.load_household(hh_dir)
    hid = _s(hh["household"].get("household_id")) or hh["slug"]
    if not _s(carrier):
        raise ApplicationError("Say which carrier, by its full name.")
    product_type = _s(product_type).lower()
    if not product_type:
        raise ApplicationError("Say which product type (term, whole_life, iul, final_expense, annuity or other).")
    if not case_id:
        # The same application asked for twice is the same case: a preparing case for this household,
        # carrier, product and insured is reused, never duplicated.
        same = []
        for cp in sorted((Path(data_dir) / "cases").glob("%s-APP-*.md" % hid)):
            if cp.name.endswith("-packet.md"):
                continue
            fm = records.read_frontmatter(cp)
            if (_s(fm.get("status")).lower() == "preparing"
                    and _s(fm.get("carrier")).lower() == _s(carrier).lower()
                    and _s(fm.get("product_type")).lower() == product_type
                    and (not _s(product_name) or _s(fm.get("product_name")).lower() == _s(product_name).lower())
                    and (not _s(insured_person_id) or _s(fm.get("insured_person_id")) == _s(insured_person_id))):
                same.append((cp.stem, fm))
        if len(same) == 1:
            return {"result": "already_on_file", "case_id": same[0][0], "case": same[0][1]}
        if len(same) > 1:
            return {"result": "which_one", "case_ids": [c for c, _ in same],
                    "say": "There's more than one application being prepared for that. Which one?"}
        n = 1
        while case_path(data_dir, "%s-APP-%d" % (hid, n)).exists():
            n += 1
        case_id = "%s-APP-%d" % (hid, n)
    p = case_path(data_dir, case_id)
    if p.exists():
        fm = records.read_frontmatter(p)
        return {"result": "already_on_file", "case_id": case_id, "case": fm}
    st = _s(state).upper() or _s(hh["household"].get("state")).upper()
    ids = {_s(p.get("person_id")) for p in hh["people"]}
    if insured_person_id and insured_person_id not in ids:
        raise ApplicationError("That person isn't in this household.")
    # case-tracker's case format (templates/case.md) plus this skill's extra keys; "preparing" means being
    # prepared, not submitted, so case-tracker's pending list leaves it out.
    text = ("---\n"
            "case_id: %s\nhousehold_id: %s\nperson_id: %s\npolicy_id: %s\ncarrier: \"%s\"\nproduct_type: %s\n"
            "submitted: \nstatus: preparing\nstatus_source: agent\nstatus_as_of: %s\nstatus_checked: %s\n"
            "status_conflict: \nlast_client_update: \n"
            "insured_person_id: %s\nproduct_name: \"%s\"\nstate: %s\nstarted: %s\n"
            "---\n\n# Case notes\n\nApplication being prepared. Not submitted.\n\n## Requirements\n\n"
            "| Item (exam, phone_interview, aps, signature, payment, amendment, other) | Status (open, done, waived) "
            "| Due | Owner (agent, client, carrier, doctor_office, examiner, unknown) | Source | As of | Next check "
            "| Conflict | Note (private if medical) |\n"
            "|---|---|---|---|---|---|---|---|---|\n\n## Updates\n"
            % (case_id, hid, _s(insured_person_id), _s(policy_id), carrier.replace('"', "'"), product_type,
               today.isoformat(), today.isoformat(), _s(insured_person_id), _s(product_name).replace('"', "'"), st,
               today.isoformat()))
    paths.write_text_safely(p, text)
    return {"result": "started", "case_id": case_id, "household_id": hid, "state": st}


# The fact finder is needs-analysis's record (docs/06-data-model.md, "Fact finder"): one ```fact block per fact
# with value, status and source. needs-analysis owns the format and its reader; this uses that reader when it is
# installed, and a thin copy of the same contract until then. Disputed and reported facts are never settled.
FACT_FINDER_KEY_MAP = {
    "recommended_amount": "face_amount",
    # beneficiary_birthday isn't mapped: it isn't tied to one named beneficiary, so the agent gives it as a
    # correction for the right person instead of it being guessed onto one.
    "state": "insured_state",
    "billing_mode": "billing_mode",
    "existing_coverage": "existing_coverage",
    "existing_coverage_amount": "existing_coverage_amount",
    "replacing": "replacing",
    "exchange_1035": "exchange_1035",
    "annuity_premium": "premium_amount",
    "best_interest_worksheet": "best_interest_worksheet_done",
}
_FF_FIELDS = ("value", "status", "source", "updated", "other_value", "other_source", "other_updated")


def _read_fact_finder_local(hh_dir: Path) -> Dict[str, Dict[str, object]]:
    """Same shape as needs.read_fact_finder: {key: {value, status, source, recorded, settled, ...}}."""
    p = Path(hh_dir) / "fact-finder.md"
    if not p.is_file():
        return {}
    _fm, body = records.split_frontmatter(records.read_text(p))
    out: Dict[str, Dict[str, object]] = {}
    for raw in records.parse_blocks(body, "fact"):
        key = _s(raw.get("key")).strip()
        if not key:
            continue
        f = {k: _s(raw.get(k)) for k in _FF_FIELDS}
        status, value = f["status"], f["value"]
        row: Dict[str, object] = {"value": value, "status": status, "source": f["source"], "recorded": f["updated"],
                                  "settled": status == "confirmed" and value not in ("", "unknown"),
                                  "other_value": "", "other_source": "", "other_recorded": ""}
        if status == "disputed":
            row.update(value="", disputed_values=[
                {"value": value, "source": f["source"], "recorded": f["updated"]},
                {"value": f["other_value"], "source": f["other_source"], "recorded": f["other_updated"]}])
        if value == "unknown":
            row["value"] = ""
        out[key] = row
    return out


def read_fact_finder(hh_dir: Path) -> Dict[str, Dict[str, object]]:
    try:
        from . import needs  # needs-analysis's shared reader, when that skill is installed
        reader = getattr(needs, "read_fact_finder", None)
    except Exception:  # noqa: BLE001  not installed yet: the local copy of the same contract
        reader = None
    return reader(hh_dir) if reader else _read_fact_finder_local(hh_dir)


def _fact_finder_facts(hh_dir: Path) -> List[Tuple[str, Dict[str, object]]]:
    """(field, observation) pairs from the fact finder, in the application's field names. A confirmed fact is
    an ordinary observation; a reported one is marked unconfirmed; a disputed one gives both sides, so it can
    never settle on its own; unknown gives nothing (it stays missing)."""
    out: List[Tuple[str, Dict[str, object]]] = []
    for key, row in read_fact_finder(hh_dir).items():
        field = FACT_FINDER_KEY_MAP.get(key)
        if not field or is_private_field(field):
            continue
        src = "fact finder" + ((" (%s)" % _s(row.get("source"))) if _s(row.get("source")) else "")
        if _s(row.get("status")) == "disputed":
            for side in row.get("disputed_values") or []:
                if not _blank(side.get("value")):
                    out.append((field, {"value": side.get("value"),
                                        "source": "fact finder (%s)" % _s(side.get("source"))}))
            continue
        if _blank(row.get("value")):
            continue
        obs = {"value": row.get("value"), "source": src}
        if not row.get("settled"):
            obs["unconfirmed"] = True
        out.append((field, obs))
    return out


def _person_name(p: Dict[str, object]) -> str:
    return " ".join(x for x in (_s(p.get("first_name")), _s(p.get("last_name"))) if x)


def gather_facts(data_dir, case: Dict[str, object]) -> Dict[str, List[Dict[str, object]]]:
    """Facts from the household file and the fact finder, each with where it came from. health_notes and any
    private field are never read into the packet."""
    facts: Dict[str, List[Dict[str, object]]] = {}

    def add(field, value, source):
        if _blank(value) or is_private_field(field):
            return
        if private_problem(field, value):
            # Never copied into the packet or the fill list: an item to settle, with no value shown.
            facts.setdefault(field, []).append({"value": PRIVATE_MARK, "source": source, "private": True})
            return
        facts.setdefault(field, []).append({"value": value, "source": source})

    hid = _s(case.get("household_id"))
    if hid:
        try:
            hh_dir = households.find_household(data_dir, hid)
        except Exception:  # noqa: BLE001  no household: the facts stay missing, never guessed
            hh_dir = None
        if hh_dir is not None:
            hh = households.load_household(hh_dir)
            people = {_s(p.get("person_id")): p for p in hh["people"]}
            pol = None
            pid = _s(case.get("policy_id"))
            for p in hh["policies"]:
                if pid and _s(p.get("policy_id")) == pid:
                    pol = p
            if pol is None and not pid:
                # A new application: the one pending policy for this carrier on the household file, if exactly one.
                cands = [p for p in hh["policies"]
                         if _s(p.get("carrier")).lower() == _s(case.get("carrier")).lower()
                         and _s(p.get("status")).lower() in ("", "pending")]
                if len(cands) == 1:
                    pol = cands[0]
            src = "household file"
            ins_id = _s(case.get("insured_person_id"))
            if ins_id and ins_id in people and (pol is None or not _s(pol.get("insured_person_id"))):
                add("insured_name", _person_name(people[ins_id]), src)
                add("insured_dob", people[ins_id].get("birthday"), src)
            if pol is not None:
                ins = people.get(_s(pol.get("insured_person_id")), {})
                own = people.get(_s(pol.get("owner_person_id")), {})
                add("insured_name", _person_name(ins), src)
                add("insured_dob", ins.get("birthday"), src)
                add("owner_name", _person_name(own), src)
                add("face_amount", pol.get("face_amount"), src)
                add("product_name", pol.get("product_name"), src)
                add("billing_mode", pol.get("mode"), src)
                add("draft_day", pol.get("draft_day"), src)
                add("replacing", pol.get("replacement"), src)
                if facts.get("replacing") and yes_no(pol.get("replacement")) == "no":
                    facts["replacing"][-1]["weak"] = True  # often a default on the household file
                benes = []
                for part in [x.strip() for x in _s(pol.get("beneficiaries")).split(",") if x.strip()]:
                    bits = part.split(":")
                    bp = people.get(bits[0].strip(), {})
                    benes.append({"name": _person_name(bp) or bits[0].strip(),
                                  "relationship": _s(bp.get("relationship")),
                                  "share": bits[1].strip() if len(bits) > 1 else "",
                                  "type": bits[2].strip() if len(bits) > 2 else "primary",
                                  "dob": _s(bp.get("birthday"))})
                if benes:
                    add("beneficiaries", benes, src)
            add("insured_state", _s(case.get("state")) or _s(hh["household"].get("state")), src)
            for k, obs in _fact_finder_facts(hh_dir):
                if _blank(obs["value"]):
                    continue
                if private_problem(k, obs["value"]):
                    obs = {"value": PRIVATE_MARK, "source": obs["source"], "private": True}
                facts.setdefault(k, []).append(obs)
    for k in ("billing_mode", "face_amount", "product_name", "existing_coverage", "replacing", "payor_name",
              "payment_method", "draft_day", "premium_amount", "funding_source"):
        if k in case and not _blank(case.get(k)):
            add(k, case.get(k), "case file")
    return facts


_STATE_BLOCK = re.compile(r"```packet-state\s*\n(.*?)```", re.S)


def read_packet_state(data_dir, case_id: str) -> Dict[str, object]:
    p = packet_path(data_dir, case_id)
    if not p.is_file():
        return {}
    m = _STATE_BLOCK.search(records.read_text(p))
    if not m:
        raise ApplicationError("The packet for %s has lost its saved state, so I won't overwrite it. Nothing was "
                               "changed." % case_id)
    try:
        return json.loads(m.group(1))
    except ValueError:
        raise ApplicationError("The packet for %s can't be read back, so I won't overwrite it. Nothing was "
                               "changed." % case_id)


def facts_hash(facts, corrections) -> str:
    blob = json.dumps({"facts": facts, "corrections": corrections}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def run_preflight(data_dir, case_id: str, now: Optional[datetime] = None,
                  stale_after_days: int = catalog.DEFAULT_STALE_AFTER_DAYS) -> Dict[str, object]:
    """Preflight one case from the data folder and save the packet (the same run twice keeps one packet,
    every correction and when each open item was first seen)."""
    now = _aware(now, data_dir)
    today = records.agent_today(data_dir, now)
    case = dict(read_case(data_dir, case_id))
    case["case_id"] = _s(case.get("case_id")) or case_id
    if not _s(case.get("state")):
        hid = _s(case.get("household_id"))
        try:
            hh = households.load_household(households.find_household(data_dir, hid)) if hid else None
            case["state"] = _s(hh["household"].get("state")) if hh else ""
        except Exception:  # noqa: BLE001
            case["state"] = ""
    state = read_packet_state(data_dir, case_id)
    corrections = state.get("corrections") or {}
    facts = gather_facts(data_dir, case)
    sources = catalog.sources_for(data_dir, _s(case.get("carrier")), _s(case.get("product_type")),
                                  _s(case.get("product_name")), _s(case.get("state")), today, stale_after_days)
    out = preflight(case, facts, sources, {k: v["latest"] for k, v in corrections.items()},
                    state.get("first_seen") or {}, today)
    runs = int(state.get("runs") or 0) + 1
    new_state = {
        "case_id": case["case_id"], "created": state.get("created") or now.isoformat(timespec="seconds"),
        "updated": now.isoformat(timespec="seconds"), "runs": runs,
        "last_preflight": now.isoformat(timespec="seconds"),
        "facts_hash": facts_hash(facts, corrections),
        "checklist_status": out["checklist_status"], "source_coverage": out["source_coverage"],
        "first_seen": out["first_seen"], "corrections": corrections,
        "doc_ids": [s["source_id"] for s in out["sources"]],
    }
    last = _application_check(data_dir, [case["case_id"]], now, 24 * 3650)
    if last.get("why") == "blocked":
        out["say"].insert(1, "The application check for this case is blocked, so nothing goes into the online "
                             "application until that's fixed.")
        out["application_check"] = "blocked"
    _write_packet(data_dir, case, out, new_state)
    out["runs"] = runs
    out["packet_saved"] = True
    out["preserved_corrections"] = sorted(corrections)
    return out


def correct(data_dir, case_id: str, field: str, value, source: str, by: str = "agent",
            now: Optional[datetime] = None) -> Dict[str, object]:
    """Record a correction the agent gave (with where it came from). Kept through every later preflight; the
    old correction stays in its history."""
    now = _aware(now, data_dir)
    local = now.astimezone(_zone_of(data_dir)) if _zone_of(data_dir) else now
    field = _s(field).lower()
    if not field:
        raise ApplicationError("Say which item you're correcting.")
    problem = private_problem(field, value)
    if problem:
        raise ApplicationError(problem + " Nothing was saved.")
    if _blank(value):
        raise ApplicationError("A correction needs the right value. Nothing was saved.")
    if not isinstance(value, (list, dict)) and _HEDGE.search(_s(value)):
        raise ApplicationError("That sounds like a guess. Ask your client first, then tell me the answer. "
                               "Nothing was saved.")
    if not _s(source):
        raise ApplicationError("Say where the right value came from (for example, \"Ana on the phone today\"). "
                               "Nothing was saved.")
    if source_problem(source):
        raise ApplicationError("Where it came from has a private detail in it (a health detail or a private "
                               "number). Say it plainly, like \"Ana on the phone today\". Nothing was saved.")
    # Read, change and write under the packet's lock, so two quick corrections can't lose one.
    with paths.file_lock(packet_path(data_dir, case_id)):
        case = dict(read_case(data_dir, case_id))
        state = read_packet_state(data_dir, case_id)
        if not state:
            raise ApplicationError("Run the checklist for %s first, so the correction has a packet to go in." % case_id)
        facts = gather_facts(data_dir, case)
        corrections = state.get("corrections") or {}
        bm = re.fullmatch(r"beneficiary_(name|relationship|share|dob|type):(\d+)", field)
        if bm:
            # One detail of one beneficiary (the field name the preflight gave): change that detail in the list on
            # file and record the whole list as the correction, so the other beneficiaries stay as they were.
            current = (corrections.get("beneficiaries") or {}).get("latest", {}).get("value")
            if not isinstance(current, list):
                obs = facts.get("beneficiaries") or []
                current = obs[0]["value"] if obs and isinstance(obs[0]["value"], list) else None
            n = int(bm.group(2))
            if not isinstance(current, list) or not (1 <= n <= len(current)):
                raise ApplicationError("I can't find beneficiary %d on file. Tell me the whole beneficiary list instead. "
                                       "Nothing was saved." % n)
            new_list = [dict(b) for b in current]
            new_list[n - 1][bm.group(1)] = value
            label = "%s for %s" % (label_of("beneficiary_" + bm.group(1)), _s(new_list[n - 1].get("name")) or "beneficiary %d" % n)
            field, value = "beneficiaries", new_list
        else:
            label = label_of(field)
        replaced = [o["value"] for o in facts.get(field, []) if not private_problem(field, o["value"])]
        entry = {"value": value, "source": _s(source), "by": _s(by) or "agent",
                 "at": local.isoformat(timespec="seconds"), "replaced_values": replaced}
        hist = corrections.get(field, {}).get("history", [])
        if corrections.get(field):
            hist = hist + [corrections[field]["latest"]]
        corrections[field] = {"latest": entry, "history": hist}
        state["corrections"] = corrections
        state["updated"] = now.isoformat(timespec="seconds")
        p = packet_path(data_dir, case_id)
        text = records.read_text(p)
        block = "```packet-state\n%s\n```" % json.dumps(state, indent=1, sort_keys=True, default=str)
        paths.write_text_safely(p, _STATE_BLOCK.sub(lambda _m: block, text, count=1))
    return {"result": "recorded", "field": field, "label": label,
            "say": "Noted: %s (from %s). I'll run the checklist again to see where things stand." % (label, _s(source))}


def _write_packet(data_dir, case, out, state) -> None:
    rows = lambda items, cols: "\n".join("| " + " | ".join(_cell(i.get(c)) for c in cols) + " |" for i in items)
    parts = ["---",
             "case_id: %s" % state["case_id"],
             "household_id: %s" % _s(case.get("household_id")),
             "carrier: \"%s\"" % _s(case.get("carrier")).replace('"', "'"),
             "product_type: %s" % _s(case.get("product_type")),
             "state: %s" % _s(case.get("state")),
             "created: %s" % state["created"],
             "updated: %s" % state["updated"],
             "review_state: prepared",
             "checklist_status: %s" % state["checklist_status"],
             "source_coverage: %s" % state["source_coverage"],
             "carrier_accepted: false",
             "---", "",
             "# Case packet", "",
             "Prepared by Insured OS for the agent's review. %s" % NEVER_LINE, "",
             "## Missing", "",
             "| Item | Who fixes it | Why it's needed | Open since |", "|---|---|---|---|",
             rows(out["missing"], ["label", "owner", "why", "open_since"]), "",
             "## To settle", "",
             "| Item | What the sources say | Who fixes it | Open since |", "|---|---|---|---|",
             rows([dict(d, said="; ".join("%s (%s)" % (v["value"], v["source"]) for v in d["values"]))
                   for d in out["to_settle"]], ["label", "said", "owner", "open_since"]), "",
             "## Flagged against the carrier's material", "",
             "| Item | On file | What the material allows | Cited | Open since |", "|---|---|---|---|---|",
             rows([dict(f, allows=", ".join(f["allowed"] or [])) for f in out["flagged"]],
                  ["label", "value", "allows", "cited", "open_since"]), "",
             "## On file", "",
             "| Item | Value | Where it came from |", "|---|---|---|",
             rows(out["on_file"], ["label", "value", "source"]), "",
             "## Carrier material used", "",
             "| Material | State | Reviewed by | Reviewed on |", "|---|---|---|---|",
             rows(out["sources"], ["what", "state_words", "reviewed_by", "reviewed_on"]), "",
             "## Forms to remember", ""]
    parts += ["- " + f for f in out["forms_to_remember"]] or ["- None on file."]
    parts += ["", "## The agent enters these in the online application (never saved here)", ""]
    parts += ["- " + f for f in out["agent_enters_in_eapp"]]
    parts += ["", "## Saved state (read by the tool; please don't edit)", "",
              "```packet-state", json.dumps(state, indent=1, sort_keys=True, default=str), "```", ""]
    paths.write_text_safely(packet_path(data_dir, state["case_id"]), "\n".join(parts))


def _cell(v) -> str:
    return _s(v).replace("|", "/").replace("\n", " ")


# ---------------------------------------------------------------- the e-app plan


def _application_check(data_dir, refs: List[str], now: datetime, max_hours: float) -> Dict[str, object]:
    p = Path(data_dir) / "logs" / "compliance-log.csv"
    best = None
    for r in records.read_csv(p):
        if _s(r.get("item_type")) != "application" or _s(r.get("item_ref")) not in refs:
            continue
        when = _instant(r.get("checked_for"), data_dir) or _instant(r.get("timestamp"), data_dir)
        if when is None:
            continue
        if best is None or when >= best[0]:
            best = (when, r)
    if best is None:
        return {"ok": False, "why": "no_check",
                "say": "Blocked: the application check hasn't run for this case yet, so I won't start the online application."}
    when, row = best
    result = _s(row.get("result")).lower()
    now_utc = _aware(now, data_dir)
    when_utc = when
    if result == "blocked":
        return {"ok": False, "why": "blocked", "reason": _s(row.get("reason")),
                "say": "Blocked: the last application check for this case came back blocked, so I won't "
                       "start the online application. Run the check again once its reason is fixed."}
    if abs((now_utc - when_utc).total_seconds()) > max_hours * 3600:
        return {"ok": False, "why": "old_check",
                "say": "Blocked: the last application check for this case is more than a day old. I'll run it "
                       "again before the online application."}
    return {"ok": True, "result": result}


def eapp_plan(data_dir, case_id: str, now: Optional[datetime] = None, max_hours: float = 24.0) -> Dict[str, object]:
    """What case-runner may fill, what stays blank, what the agent enters, and where it stops. Refused until a
    preflight on the current facts and a passing application check are both on file."""
    now = _aware(now, data_dir)
    today = records.agent_today(data_dir, now)
    case = dict(read_case(data_dir, case_id))
    state = read_packet_state(data_dir, case_id)
    if not state:
        return {"result": "refused", "why": "no_preflight", "may_sign_or_submit": False,
                "say": "Blocked: there's no checklist for this application yet, so I'll run it first and we know what's "
                       "missing before anything goes into the carrier's online application."}
    facts = gather_facts(data_dir, case)
    if facts_hash(facts, state.get("corrections") or {}) != state.get("facts_hash"):
        return {"result": "refused", "why": "facts_changed", "may_sign_or_submit": False,
                "say": "Blocked: the facts changed since the last checklist, so I'll run it again first."}
    last = _instant(state.get("last_preflight"), data_dir)
    if last is not None:
        lu, nu = last, now
        if abs((nu - lu).total_seconds()) > max_hours * 3600:
            return {"result": "refused", "why": "old_preflight", "may_sign_or_submit": False,
                    "say": "Blocked: the last checklist is more than a day old, so I'll run it again first."}
    # Only a check logged for this case counts (a household-level check can't unlock a different product).
    check = _application_check(data_dir, [case_id], now, max_hours)
    if not check["ok"]:
        return {"result": "refused", "why": check["why"], "may_sign_or_submit": False, "say": check["say"]}
    case["case_id"] = case_id
    sources = catalog.sources_for(data_dir, _s(case.get("carrier")), _s(case.get("product_type")),
                                  _s(case.get("product_name")), _s(case.get("state")) or "", today)
    pf = preflight(case, facts, sources, {k: v["latest"] for k, v in (state.get("corrections") or {}).items()},
                   state.get("first_seen") or {}, today)
    # Replacement paperwork lives in the online application: existing coverage and replacement must be settled.
    open_fields = {i["field"] for i in pf["missing"]} | {d["field"] for d in pf["to_settle"]}
    if open_fields & {"existing_coverage", "replacing", "exchange_1035"}:
        return {"result": "refused", "why": "replacement_open", "may_sign_or_submit": False,
                "say": "Blocked: whether they have coverage now, or whether this replaces it, is still open, and "
                       "that decides the replacement forms. Settle it with your client first."}
    # The check again, as a dry run on the facts the packet holds now, so it can't pass on older answers.
    vals = {i["field"]: i["value"] for i in pf["on_file"]}
    item = {"case_id": case_id, "person_id": _s(case.get("insured_person_id")),
            "household_id": _s(case.get("household_id")), "product_type": _s(case.get("product_type")),
            "state": _s(vals.get("insured_state")) or _s(case.get("state"))}
    for k in ("existing_coverage", "replacing", "exchange_1035", "best_interest_worksheet_done"):
        if not _blank(vals.get(k)):
            item[k] = yes_no(vals.get(k)) == "yes" if yes_no(vals.get(k)) else vals.get(k)
    from .compliance import engine
    recheck = engine.check_application(item, data_dir=data_dir, now=now, dry_run=True)
    if _s(recheck.get("result")) not in ("pass", "warn", "fixed"):
        return {"result": "refused", "why": "recheck_blocked", "may_sign_or_submit": False,
                "reasons": [r.get("code") for r in recheck.get("reasons") or []],
                "say": check_line(dict(recheck, result="blocked"))["blocked_line"]}
    warnings = [_s(r.get("message")) for r in recheck.get("reasons") or []
                if _s(r.get("severity")).lower() == "warn" and _s(r.get("message"))]
    leave_blank = [i["label"] for i in pf["missing"]] + [d["label"] for d in pf["to_settle"]] + \
                  ["%s (flagged)" % f["label"] for f in pf["flagged"]]
    # Nothing open is ever typed: every flagged or to-settle field, and checklist-only answers, stay out.
    held = {f["field"] for f in pf["flagged"]}
    for d in pf["to_settle"]:
        f = d["field"].split(":", 1)[1] if d["field"].startswith("source:") else d["field"]
        held.add("beneficiaries" if f.startswith("beneficiary_shares_") else f.split(":")[0])
    held |= CHECKLIST_ONLY
    fill = [{"label": i["label"], "value": i["value"]} for i in pf["on_file"] if i["field"] not in held]
    return {
        "result": "ready_for_watched_fill",
        "case_id": case_id, "carrier": _s(case.get("carrier")),
        "fill_from_packet": fill, "leave_blank": leave_blank,
        "agent_enters": pf["agent_enters_in_eapp"],
        "stop_before": STOP_BEFORE,
        "portal_coverage": "unverified",
        "may_sign_or_submit": False,
        "warnings": warnings, "forms_to_remember": pf["forms_to_remember"],
        "session_lines": ["carrier: %s" % _s(case.get("carrier")), "case_id: %s" % case_id,
                          "started: %s" % now.isoformat(timespec="minutes")],
        "say": ["I'm going to fill the carrier's online application. Please keep an eye on the screen. I'll stop before "
                "anything gets signed or sent.",
                "Filling %s's online application this way hasn't been tested yet, so I'll go page by page and you watch each "
                "one." % (_s(case.get("carrier")) or "this carrier"),
                "You sign in yourself; I never type or keep your portal password.",
                ] + (["Before the application: %s" % " ".join(pf["forms_to_remember"])] if pf["forms_to_remember"]
                     else []) + [
                ("1 item stays blank until you have it." if len(leave_blank) == 1 else
                 "%d items stay blank until you have them." % len(leave_blank)) if leave_blank else
                "Nothing on the checklist is blank, but you still review every page.",
                NEVER_LINE],
    }
