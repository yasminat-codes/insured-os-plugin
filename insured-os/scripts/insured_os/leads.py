"""The lead engine's record logic (lead-engine skill): intake with source, cost and consent proof,
duplicates, the lead source scorecard, aged lead revival and a simple lead score.

Standard library only, Python 3.9+. Book reading is setup's importer (importer.py): this module
calls its functions (read_table, map_columns, normalize, lead_row, apply_stops, append_leads) and
never copies them. What it adds on top, for leads bought or captured:

  - cost: from a cost column, else --cost per lead, else a total split across the rows, else the
    source's cost_per_lead in leads/sources.csv. Never guessed.
  - consent proof: a row's consent counts as "yes" only with a date, a source and a wording id,
    and only when that wording is on the agent's own list (rules/consent-wording.md), was in use on
    that date and fits that source (decision D19, compliance _data.wording_fit). Anything less is
    unknown: the row comes in with blank consent and a consent_missing flag. Nothing in a file
    ever turns into consent without all of that.
  - consent is written by records.record_consent_grant, the same writer ios_consent.py uses: one
    "granted" line per channel in logs/consent-log.csv and the lead row's consent fields.
  - duplicates: setup's own warnings (duplicate_on_file, duplicate_in_file), counted.
  - the scorecard, revival selection and score read every lead list (records.lead_files) except
    leads/sources.csv, which is the source list, not a lead list.

Rules that never bend (docs/07-compliance.md): nothing here sends anything. Revival selects only
leads with written consent on record for the channel and no stop that reaches it. A manual call
still goes through the compliance check (Do Not Call, hours, call limits).
"""

import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import identity, importer, records
from .compliance import _data as cdata
from .compliance import rules as _rules

LEADS_FILE = importer.LEADS_FILE
SOURCES_FILE = "leads/sources.csv"
SOURCES_HEADER = list(records.CSV_HEADERS[SOURCES_FILE])
SOURCE_TYPES = ("exclusive", "shared", "aged", "live_transfer", "ads", "referral", "warm", "event", "mail", "social")

# Lead statuses (docs/06-data-model.md) and what each one counts toward on the scorecard.
CONTACTED = frozenset(("contacted", "appointment_set", "no_show", "presented", "app_submitted", "issued",
                       "not_interested", "opted_out"))  # an opt-out came back from a message that reached them
APPOINTMENT = frozenset(("appointment_set", "no_show", "presented", "app_submitted", "issued"))
APP = frozenset(("app_submitted", "issued"))
SALE = frozenset(("issued",))
# Never revived: they bought, have an app in, asked to stop everything, or can't be reached.
NOT_REVIVED = frozenset(("app_submitted", "issued", "opted_out", "bad_number", "not_interested"))
NOT_REVIVED_WHY = {"app_submitted": "They already have an application in.", "issued": "They already bought.",
                   "opted_out": "They opted out of everything.", "bad_number": "Their number is marked bad.",
                   "not_interested": "They said they weren't interested, so a revival message isn't sent to them."}
# A Do Not Call registry listing (not the agent's own list) that a call by hand can clear only with a business
# relationship (an inquiry in the last 3 months) or written consent for calls.
REGISTRY_DNC = frozenset(("national", "state", "both"))
INQUIRY_WINDOW_DAYS = 90

CENT = Decimal("0.01")

# The simple lead score (0 to 100). Plain points, shown with their reasons, so the agent can see why.
SCORE_POINTS = {
    "fresh_1_day": 30, "fresh_7_days": 20, "fresh_30_days": 10,
    "phone": 15, "email": 5, "texting_consent": 15, "licensed_state": 15, "status_new": 10,
    "product_interest": 10,
}

# ---------------------------------------------------------------- columns only the lead engine reads


def norm_header(name: str) -> str:
    """A column name in the importer's own normal form (setup's importer._norm_header)."""
    return importer._norm_header(name)


def stop_field(norm: str) -> str:
    """The stop field setup's importer reads this column as (importer._guess_flag), or ""."""
    return importer._guess_flag(norm)


_norm = norm_header

_COST_EXACT = {"cost", "lead cost", "price", "lead price", "cpl", "cost per lead", "price per lead", "amount paid",
               "price paid", "cost each", "unit cost", "unit price", "lead charge", "charge"}
_COST_NOT = re.compile(r"\b(face|coverage|benefit|premium|policy|income|salary|budget|death|monthly|annual)\b")
_CONSENT_WORD = re.compile(r"\b(consent\w*|opt ?in|opted ?in|tcpa|permission|agreed)\b")
# A consent column that says the opposite (a stop, a withdrawal, a refusal) is never read as consent.
_NEGATED = re.compile(r"\b(out|optout|revoked?|revocation|withdrawn|withdraw\w*|declined?|denied|refused|refusal|"
                      r"stop\w*|not|do not|dont|don t|unsub\w*|removed?|dnc|dnd|cancel\w*|no)\b")
_DATE_WORD = re.compile(r"\b(date|dated|time|timestamp|when|on|at)\b")
_SOURCE_WORD = re.compile(r"\b(source|url|page|form|site|website|where|cert|certificate|trustedform|jornaya|"
                          r"leadid|proof)\b")
_PROOF_NAME = re.compile(r"trustedform|jornaya|\bleadid\b|\blead id token\b")
_WORDING_WORD = re.compile(r"\b(wording|language|disclosure|disclaimer|script)\b")
_ID_WORD = re.compile(r"\b(id|ref|reference|version|number|code|no)\b")
_SMS_WORD = re.compile(r"\b(sms|text|texts|texting|txt)\b")
_CALL_WORD = re.compile(r"\b(call|calls|calling|phone|voice|dial\w*)\b")
_EMAIL_WORD = re.compile(r"\b(email|e mail)\b")

YES_VALUES = {"yes", "y", "true", "t", "1", "x", "agreed", "opted in", "opt in", "optin", "granted", "given",
              "consented", "ok", "checked", "si", "sí"}
NO_VALUES = {"no", "n", "false", "f", "0", "declined", "denied", "refused", "not given", "none", "unchecked"}

# What a consent wording on the agent's list covers, read from its text.
_COVERS = {"sms": re.compile(r"\b(texts?|texting|text messages?|sms|messages?)\b", re.I),
           "call": re.compile(r"\b(calls?|calling)\b", re.I),
           "email": re.compile(r"\be-?mails?\b", re.I)}


def _named_channels(n: str) -> List[str]:
    out = []
    if _SMS_WORD.search(n):
        out.append("sms")
    if _CALL_WORD.search(n):
        out.append("call")
    if _EMAIL_WORD.search(n):
        out.append("email")
    return out


def find_lead_columns(header: List[str], flag_columns=()) -> Dict[str, object]:
    """The columns setup's importer doesn't read and the lead engine does: cost and consent proof.

    Returns {"cost": column or "", "consent": [(column, [channels])], "generic_consent": [columns that
    name no channel], "consent_date", "consent_source", "consent_wording_ref" (each a column or ""),
    "withdrawn": [(column, [channels])]}.

    Never claimed: a column setup's importer reads as a stop (importer._guess_flag, "TCPA Opt Out",
    "Do Not Text"), or one the agent mapped as a stop (flag_columns). Those stay with the opt-out screen.
    A consent column that says the opposite ("Opt In Revoked", "SMS Opt-In Withdrawn", "Consent
    Declined") is never consent: it goes in "withdrawn", and import_csv hands it to the opt-out screen
    as a stop column. The Insured OS names themselves (consent_sms, consent_call, consent_date,
    consent_source, consent_wording_ref) are read too."""
    out: Dict[str, object] = {"cost": "", "consent": [], "generic_consent": [], "consent_date": "",
                              "consent_source": "", "consent_wording_ref": "", "withdrawn": []}
    flagged = {str(c).lower() for c in flag_columns or ()}
    for col in header:
        n = _norm(col)
        if not n or col.lower() in flagged or stop_field(n):
            continue
        if not out["cost"] and (n in _COST_EXACT or (re.search(r"\b(cost|price|cpl)\b", n) and not _COST_NOT.search(n))):
            out["cost"] = col
            continue
        proof_name = bool(_PROOF_NAME.search(n))
        words = n.split()
        # "no" as the last word is a number ("Consent Wording No"), not a refusal.
        negated = bool(_NEGATED.search(" ".join(words[:-1]) if words[-1] == "no" else n))
        if not negated and (n in ("consent wording ref", "wording ref", "wording id", "consent wording id", "wording")
                            or (_WORDING_WORD.search(n) and (_ID_WORD.search(n) or _CONSENT_WORD.search(n)))
                            or (_CONSENT_WORD.search(n) and _ID_WORD.search(n) and not _DATE_WORD.search(n)
                                and not _SOURCE_WORD.search(n) and not proof_name)):
            if not out["consent_wording_ref"]:
                out["consent_wording_ref"] = col
            continue
        if not _CONSENT_WORD.search(n) and not proof_name:
            continue
        if negated and not proof_name:
            out["withdrawn"].append((col, _named_channels(n) or ["all"]))
            continue
        if _DATE_WORD.search(n) and not _SOURCE_WORD.search(n) and not proof_name:
            if not out["consent_date"]:
                out["consent_date"] = col
            continue
        if _SOURCE_WORD.search(n) or proof_name:
            if not out["consent_source"]:
                out["consent_source"] = col
            continue
        if re.search(r"\b(ip|ip address|user agent|browser)\b", n):
            continue  # proof details, not consent itself
        channels = _named_channels(n)
        if not channels:
            out["generic_consent"].append(col)
        out["consent"].append((col, channels or ["sms", "call"]))  # a plain TCPA consent: calls and texts
    return out


def wording_covers(text: str) -> List[str]:
    """The channels a consent wording's text says it covers (texts, calls, email). [] when it says none."""
    return [ch for ch, rx in _COVERS.items() if rx.search(str(text or ""))]


def parse_money(value) -> Optional[Decimal]:
    """$2.50, 2.5, 1,250.00 or USD 3 as a Decimal. None when blank, unreadable or below zero."""
    s = str(value or "").strip().lower()
    if not s:
        return None
    s = re.sub(r"^(usd|us\$|\$)\s*", "", s)
    s = s.replace("$", "").replace(",", "").strip()
    if s in ("free", "none"):
        return Decimal("0")
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if d < 0 or not d.is_finite():
        return None
    return d.quantize(CENT, rounding=ROUND_HALF_UP)


def money_text(d: Optional[Decimal]) -> str:
    return "" if d is None else str(d.quantize(CENT, rounding=ROUND_HALF_UP))


def split_total(total: Decimal, count: int) -> List[Decimal]:
    """A total split into count costs that add up to it exactly, to the cent (the first rows take any
    leftover cent): 100.00 over 3 is 33.34, 33.33, 33.33."""
    if count <= 0:
        return []
    cents = int((total.quantize(CENT, rounding=ROUND_HALF_UP) * 100).to_integral_value())
    base, extra = divmod(cents, count)
    return [Decimal(base + (1 if i < extra else 0)) / 100 for i in range(count)]


# ---------------------------------------------------------------- sources


def read_sources(data_dir) -> List[Dict[str, str]]:
    """leads/sources.csv rows ([] when there's no file)."""
    if data_dir is None:
        return []
    return records.read_csv(Path(data_dir) / SOURCES_FILE)


def source_key(text) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split())


def find_source(sources: List[Dict[str, str]], name) -> Optional[Dict[str, str]]:
    """The sources.csv row for a source name or id, matched without case or punctuation."""
    key = source_key(name)
    if not key:
        return None
    for row in sources:
        if key in (source_key(row.get("name")), source_key(row.get("source_id"))):
            return row
    return None


def new_source_id(sources: List[Dict[str, str]], name) -> str:
    base = "-".join(source_key(name).split())[:40] or "source"
    taken = {str(r.get("source_id") or "").strip() for r in sources}
    cand, n = base, 2
    while cand in taken:
        cand = "%s-%d" % (base, n)
        n += 1
    return cand


def add_source(data_dir, name, type_="", cost_per_lead=None, vendor_contact="", consent_proof_available="",
               notes="", dry_run: bool = False) -> Dict[str, object]:
    """Add a source to leads/sources.csv, once. Returns {"added", "row"}; an existing source isn't
    changed (the agent edits a source's cost by saying so, and the SKILL asks first)."""
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("A source needs a name (the vendor, \"Facebook\", \"referral\").")
    type_ = str(type_ or "").strip().lower().replace(" ", "_").replace("-", "_")
    if type_ and type_ not in SOURCE_TYPES:
        raise ValueError("The source type must be one of: %s." % ", ".join(SOURCE_TYPES))
    proof = str(consent_proof_available or "").strip().lower()
    if proof and proof not in ("yes", "no"):
        raise ValueError("consent_proof_available is yes or no.")
    sources = read_sources(data_dir)
    hit = find_source(sources, name)
    if hit is not None:
        return {"added": False, "row": hit}
    cost = parse_money(cost_per_lead) if cost_per_lead not in (None, "") else None
    if cost_per_lead not in (None, "") and cost is None:
        raise ValueError("I couldn't read %r as a cost per lead." % cost_per_lead)
    row = {"source_id": new_source_id(sources, name), "name": name, "type": type_,
           "cost_per_lead": money_text(cost), "vendor_contact": " ".join(str(vendor_contact or "").split()),
           "consent_proof_available": proof, "notes": " ".join(str(notes or "").split())}
    if not dry_run:
        records.append_csv(Path(data_dir) / SOURCES_FILE, row, SOURCES_HEADER)
    return {"added": True, "row": row}


# ---------------------------------------------------------------- consent proof


def consent_proof(row: Dict[str, str], cols: Dict[str, object], wording_rows, lead_source: str = "",
                  today: Optional[date] = None) -> Dict[str, object]:
    """Does this row prove written consent? Returns {"status": "yes" | "missing", "channels", "declined",
    "date", "source", "wording_ref", "code", "why"}.

    "yes" needs all of: a consent column that says yes (a file with only a date, a source and a wording
    id isn't enough: it has to say they agreed), a readable date that isn't in the future, a consent
    source, a wording id, and that wording on the agent's list, in use by that date and fitting that
    source (decision D19). The place check uses the file's consent source alone; the lead source the
    agent typed (lead_source) is never added to it, so a vendor's name can't make a wording fit. The
    channels are the ones the yes column names (a plain TCPA column: texts and calls) that the
    wording's own text covers; with no wording text to read, only the channels a column names.
    "declined" lists the channels a channel-named column says no to ("SMS Consent: no")."""
    today = today or date.today()
    out: Dict[str, object] = {"status": "missing", "channels": [], "declined": [], "date": "", "source": "",
                              "wording_ref": "", "code": "", "why": ""}

    def missing(code, why):
        out["code"], out["why"] = code, why
        return out

    flagged = list(cols.get("consent") or [])
    generic = set(cols.get("generic_consent") or [])
    said_yes: List[str] = []
    named_yes: List[str] = []
    said_anything = False
    for col, chans in flagged:
        v = " ".join(str(row.get(col) or "").strip().lower().split())
        if v:
            said_anything = True
        if v in YES_VALUES:
            for c in chans:
                if c not in said_yes:
                    said_yes.append(c)
                if col not in generic and c not in named_yes:
                    named_yes.append(c)
        elif v in NO_VALUES and col not in generic:
            for c in chans:
                if c not in out["declined"]:
                    out["declined"].append(c)
    d_col, s_col, w_col = cols.get("consent_date"), cols.get("consent_source"), cols.get("consent_wording_ref")
    raw_date = str(row.get(d_col) or "").strip() if d_col else ""
    raw_source = " ".join(str(row.get(s_col) or "").split()) if s_col else ""
    ref = " ".join(str(row.get(w_col) or "").split()) if w_col else ""
    if not flagged:
        if raw_date or raw_source or ref:
            return missing("consent_no_yes_column", "The file gives consent details but no column that says they "
                                                    "agreed, so it can't count as written consent.")
        return missing("consent_not_in_file", "The file has no consent for this lead.")
    if not said_yes:
        if said_anything:
            return missing("consent_no", "The file says no consent for this lead.")
        return missing("consent_blank", "The file's consent column is blank for this lead.")
    if not raw_date:
        return missing("consent_no_date", "No consent date, so it can't count as written consent.")
    when = importer.parse_date(raw_date)
    if when is None:
        return missing("consent_date_unreadable", "I couldn't read the consent date \"%s\"." % raw_date)
    if when > today:
        return missing("consent_date_future", "The consent date (%s) is after today." % when.isoformat())
    if not raw_source:
        return missing("consent_no_source", "No consent source (the form or page where they agreed).")
    if not ref:
        return missing("consent_no_wording", "No consent wording id, so there's no proof of the words they agreed to.")
    fit = cdata.wording_fit(wording_rows, ref, when, raw_source)
    problem = fit.get("problem") or ""
    wrow = fit.get("row") or {}
    if problem == "list_unreadable":
        return missing("consent_list_unreadable", "I can't read your consent wording list (rules/consent-wording.md), "
                                                  "so I can't confirm %s is on it." % ref)
    if problem == "not_on_list":
        return missing("consent_wording_not_listed", "%s isn't on your consent wording list (rules/consent-wording.md). "
                                                     "Until that wording is on your list, this consent can't be used "
                                                     "for automated texts or calls." % ref)
    if problem == "before_wording":
        return missing("consent_before_wording", "%s went into use on %s, after this consent (%s), so it can't be the "
                                                 "wording they saw." % (wrow.get("ref") or ref, wrow.get("date_text"),
                                                                        when.isoformat()))
    if problem == "source_mismatch":
        return missing("consent_source_mismatch", "%s is listed as used on \"%s\", and this consent came from \"%s\"."
                       % (wrow.get("ref") or ref, wrow.get("used_on"), raw_source))
    text = str(wrow.get("text") or "").strip()
    covered = wording_covers(text) if text else list(named_yes)
    channels = [c for c in said_yes if c in covered]
    if not channels:
        return missing("consent_wording_channels",
                       "%s doesn't say it covers %s, so this consent can't be used for them." % (
                           wrow.get("ref") or ref, " or ".join({"sms": "texts", "call": "calls", "email": "email"}[c]
                                                               for c in said_yes))
                       if text else "Your list has no text for %s, and the file doesn't say which channel the "
                                    "consent is for, so I can't tell what it covers." % (wrow.get("ref") or ref))
    out.update({"status": "yes", "channels": channels, "date": when.isoformat(), "source": raw_source,
                "wording_ref": str(wrow.get("ref") or ref), "code": "", "why": ""})
    return out


# ---------------------------------------------------------------- import


class LeadImport:
    """What import_csv read: the table, setup's column map, who's on file, the normalized records
    (setup's shape plus "cost", "cost_from", "consent_proof"), the lead engine's own columns and notes."""

    def __init__(self, table, mapping, on_file, recs, lead_cols, notes):
        self.table = table
        self.mapping = mapping
        self.on_file = on_file
        self.recs = recs
        self.lead_cols = lead_cols
        self.notes = notes


def import_csv(path=None, data_dir=None, table=None, source=None, cost=None, total_cost=None,
               column_overrides=None, flag_overrides=None, today: Optional[date] = None) -> LeadImport:
    """Read a lead file (CSV, .xlsx, .vcf, or a table already read) with setup's importer, then add
    the lead engine's cost and consent proof to each record. Writes nothing.

    source: the lead source for rows with no source column. cost: the cost of each lead (any money
    text) for rows with no cost column. total_cost: what the whole file cost, split across its rows
    to the cent. Raises importer.ImportProblem (plain words) when the file can't be read, and
    ValueError for a cost that can't be read."""
    today = today or date.today()
    if table is None:
        table = importer.read_table(path)
    flags = dict(flag_overrides or {})
    overrides = dict(column_overrides or {})
    named = {k.lower() for k in list(overrides) + list(flags)}
    lead_cols = find_lead_columns(table.header, flag_columns=list(flags))
    withdrawn_cols = []
    for col, chans in lead_cols.get("withdrawn") or []:
        if col.lower() in named:
            continue
        # "Opt In Revoked", "SMS Opt-In Withdrawn": a stop, so setup's opt-out screen reads it as one.
        flags[col] = (importer.SMS_ONLY if chans == ["sms"] else "opted_out", [])
        withdrawn_cols.append(col)
    for key in ("cost", "consent_date", "consent_source", "consent_wording_ref"):
        col = lead_cols.get(key)
        if col and col.lower() not in {k.lower() for k in overrides}:
            overrides[col] = "ignore"  # the lead engine reads these; the importer leaves them alone
    for col, _chans in lead_cols.get("consent") or []:
        if col.lower() not in {k.lower() for k in overrides}:
            overrides[col] = "ignore"
    mapping = importer.map_columns(table.header, overrides, flags or None, table.seen_dropped, table.extra_columns)
    on_file = importer.OnFile(data_dir)
    recs = importer.normalize(table, mapping, on_file, today=today, source_label=" ".join(str(source or "").split()))
    notes: List[str] = []
    each = parse_money(cost) if cost not in (None, "") else None
    if cost not in (None, "") and each is None:
        raise ValueError("I couldn't read %r as the cost of each lead." % cost)
    total = parse_money(total_cost) if total_cost not in (None, "") else None
    if total_cost not in (None, "") and total is None:
        raise ValueError("I couldn't read %r as what the file cost in total." % total_cost)
    if each is not None and total is not None:
        raise ValueError("Give the cost of each lead or the total for the file, not both.")
    sources = read_sources(data_dir) if data_dir is not None else []
    wording_rows = cdata.consent_wording_rows(data_dir) if data_dir is not None else None
    licensed = None
    if data_dir is not None:
        try:
            licensed = _rules.licensed_states(str(data_dir))
        except Exception:  # noqa: BLE001  an unreadable profile never blocks; the check adds its own note
            licensed = None
    cost_col = lead_cols.get("cost") or ""
    real = [r for r in recs if not any(w["code"] == "empty_row" for w in r["warnings"])]
    shares = split_total(total, len(real)) if total is not None else []
    share_of = {id(r): s for r, s in zip(real, shares)}
    for (row_no, row), rec in zip(table.rows, recs):
        value, how = None, ""
        if cost_col and str(row.get(cost_col) or "").strip():
            value = parse_money(row.get(cost_col))
            how = "file" if value is not None else ""
            if value is None:
                rec["warnings"].append(importer._warn("cost_unreadable", "I couldn't read the cost \"%s\" in %s."
                                                      % (str(row.get(cost_col)).strip(), cost_col)))
        if value is None and each is not None:
            value, how = each, "given"
        if value is None and id(rec) in share_of:
            value, how = share_of[id(rec)], "total_split"
        if value is None:
            hit = find_source(sources, rec.get("source"))
            if hit is not None and parse_money(hit.get("cost_per_lead")) is not None:
                value, how = parse_money(hit.get("cost_per_lead")), "sources.csv"
        rec["cost"] = money_text(value)
        rec["cost_from"] = how
        if value is None and not any(w["code"] == "empty_row" for w in rec["warnings"]):
            rec["warnings"].append(importer._warn("cost_missing", "No cost for this lead. Ask the agent what each "
                                                                  "lead cost (0 for a free one)."))
        if not str(rec.get("source") or "").strip() and not any(w["code"] == "empty_row" for w in rec["warnings"]):
            rec["warnings"].append(importer._warn("source_missing", "No lead source. Ask the agent where these leads "
                                                                    "came from."))
        state = str(rec.get("state") or "").strip().upper()
        if licensed and state and state not in licensed and not any(w["code"] == "empty_row" for w in rec["warnings"]):
            rec["warnings"].append(importer._warn("not_licensed_state", "This lead lives in %s, where you're not "
                                                  "licensed. They come in as a lead, but you can't quote, sell or "
                                                  "advise there." % state))
        proof = consent_proof(row, lead_cols, wording_rows, str(rec.get("source") or ""), today)
        rec["consent_proof"] = proof
        if proof.get("declined"):
            rec["warnings"].append(importer._warn("consent_declined", "The file says they said no to %s."
                                                  % " and ".join({"sms": "texts", "call": "calls", "email": "email"}[c]
                                                                 for c in proof["declined"]),
                                                  channels=list(proof["declined"])))
        if proof["status"] == "yes":
            rec["consent"] = "proven"
            rec["consent_channels"] = list(proof["channels"])
        elif not any(w["code"] == "empty_row" for w in rec["warnings"]):
            rec["warnings"].append(importer._warn("consent_missing", proof["why"] + " No automated texts or calls "
                                                  "to this lead; a call the agent dials by hand still goes through the "
                                                  "compliance check (Do Not Call, hours, call limits).",
                                                  reason=proof["code"]))
    if withdrawn_cols:
        notes.append("%s %s read as a stop column: a yes there means they asked to stop, so the opt-out screen "
                     "checks it." % (", ".join(withdrawn_cols), "is" if len(withdrawn_cols) == 1 else "are"))
    if wording_rows is None and data_dir is not None:
        notes.append("I couldn't read your consent wording list (rules/consent-wording.md), so no consent in this "
                     "file can be confirmed yet.")
    if data_dir is None:
        notes.append("No Insured OS folder, so I couldn't check for people already on file or confirm any consent.")
    if total is not None:
        notes.append("The total of %s is split across %d lead%s to the cent." % (money_text(total), len(real),
                                                                                "" if len(real) == 1 else "s"))
    return LeadImport(table, mapping, on_file, recs, lead_cols, notes)


DUPLICATE_CODES = ("duplicate_on_file", "duplicate_in_file")


def dedupe(recs: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """The records that repeat someone already on file (same phone or email, any lead list, household or
    CRM file) or an earlier row of the same file. Setup's importer finds them; this collects them."""
    out = []
    for rec in recs:
        codes = [w for w in rec.get("warnings") or [] if w.get("code") in DUPLICATE_CODES]
        if codes:
            out.append({"row": rec.get("row"), "name": display_name(rec), "how": codes[0]["code"],
                        "message": codes[0]["message"], "person_id": codes[0].get("person_id", "")})
    return out


def flag_missing_consent(recs: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """The records whose consent isn't proven, with the plain reason. They get no automated texts or calls."""
    out = []
    for rec in recs:
        if any(w.get("code") == "empty_row" for w in rec.get("warnings") or []):
            continue
        proof = rec.get("consent_proof") or {}
        if proof.get("status") != "yes":
            out.append({"row": rec.get("row"), "name": display_name(rec), "reason": proof.get("code", ""),
                        "why": proof.get("why", "")})
    return out


def display_name(rec: Dict[str, object]) -> str:
    name = " ".join(str(rec.get(k) or "").strip() for k in ("first_name", "last_name")).strip()
    if name:
        return name
    for key in ("phones", "emails"):
        vals = rec.get(key) or []
        if vals:
            return str(vals[0])
    return "row %s" % rec.get("row")


STOP_SCREEN_STATUSES = ("needs_stop_recorded", "stopped_on_file", "unclear")


def asked_to_stop(rec: Dict[str, object]) -> bool:
    """Did this person ask to stop (or may have)? A stop column in the file ("TCPA Opt Out", "SMS Opt-In
    Withdrawn", "Opt In Revoked"), a stop already on file, or a possible stop in the notes. Any of these and
    none of the file's consent counts: the lead comes in with consent no and no granted line is logged."""
    screen = rec.get("screen") or {}
    return bool(screen.get("stop_channels")) or screen.get("status") in STOP_SCREEN_STATUSES


def lead_rows_for(recs: List[Dict[str, object]]) -> List[Dict[str, str]]:
    """The leads/open-leads.csv rows for records about to be written: setup's lead_row, plus cost, and
    consent no on whatever a stop on file covers (setup's apply_stops). A person who asked to stop gets
    consent no on texts and calls both, whatever the file's consent columns say (iteration 4, eval 8).
    Consent "yes" is never put in here: it's written afterwards by record_consent_grant, with its log line."""
    out = []
    for rec in recs:
        row = importer.lead_row(rec, "")
        row["cost"] = str(rec.get("cost") or "")
        importer.apply_stops(row, (rec.get("screen") or {}).get("stop_channels") or [])
        if asked_to_stop(rec):
            for field in ("consent_sms", "consent_call"):
                if field in row:
                    row[field] = "no"
        out.append(row)
    return out


def write_import(data_dir, recs: List[Dict[str, object]], taken_ids, now=None) -> Dict[str, object]:
    """Add the records to leads/open-leads.csv (setup's append_leads: one safe whole-file write, under the
    lock), then record proven consent with records.record_consent_grant, one channel at a time, and
    add any new source to leads/sources.csv. Returns {"ids", "consent_recorded", "consent_not_recorded",
    "sources_added"}."""
    rows = lead_rows_for(recs)
    ids = importer.append_leads(data_dir, rows, set(taken_ids or ())) if rows else []
    recorded, not_recorded, linked = [], [], []
    for rec, lid, row in zip(recs, ids, rows):
        rec["lead_id"] = lid
        proof = rec.get("consent_proof") or {}
        stopped = (rec.get("screen") or {}).get("stop_channels") or []
        if stopped:
            linked.extend(link_stops(data_dir, lid, rec.get("phones") or [], rec.get("emails") or [], now=now))
        if proof.get("status") != "yes":
            continue
        if stopped or asked_to_stop(rec) or row.get("status") == "opted_out":
            not_recorded.append({"lead_id": lid, "name": display_name(rec),
                                 "why": "a stop on file covers them, so their consent stays no"})
            continue
        person = records.get_person(data_dir, person_id=lid)
        for ch in proof.get("channels") or []:
            try:
                records.record_consent_grant(data_dir, person, ch, str(proof.get("source")), when=proof.get("date"),
                                             wording_ref=str(proof.get("wording_ref")), now=now)
                recorded.append({"lead_id": lid, "channel": ch, "date": proof.get("date"),
                                 "wording_ref": proof.get("wording_ref")})
            except ValueError as exc:
                not_recorded.append({"lead_id": lid, "name": display_name(rec), "channel": ch, "why": str(exc)})
    added = []
    seen = set()
    for rec in recs:
        name = " ".join(str(rec.get("source") or "").split())
        if not name or source_key(name) in seen:
            continue
        seen.add(source_key(name))
        any_proof = any((r.get("consent_proof") or {}).get("status") == "yes" for r in recs
                        if source_key(r.get("source")) == source_key(name))
        res = add_source(data_dir, name, consent_proof_available="yes" if any_proof else "no",
                         cost_per_lead=rec.get("cost") if rec.get("cost_from") == "given" else None)
        if res["added"]:
            added.append(res["row"])
    return {"ids": ids, "consent_recorded": recorded, "consent_not_recorded": not_recorded, "sources_added": added,
            "stops_linked": linked}


def link_stops(data_dir, lead_id: str, phones, emails, now=None) -> List[Dict[str, str]]:
    """Tie the stops already on file for this lead's phone or email to its new lead id.

    A stop found at intake was recorded before the lead existed, so its line names a phone or an
    email. For each such line, one more line is added with the lead id in person_id, the same
    channel and the same time (the stop is as old as it was), so the stop follows the person even
    after a new number or an email-only match. Nothing is ever taken away: it only adds stops.
    A line that's already there for this id and channel isn't added again. Returns the lines added."""
    lead_id = str(lead_id or "").strip()
    if not lead_id:
        return []
    keys = set()
    for p in phones or []:
        keys.update(identity.phone_keys(p))
    for e in emails or []:
        keys.update(identity.email_keys(e))
    if not keys:
        return []
    path = Path(data_dir) / "logs" / "opt-outs.csv"
    rows = records.read_csv(path) + records.read_csv(records.pending_path(path))
    have = {((r.get("person_id") or "").strip(), (r.get("channel") or "").strip().lower()) for r in rows}
    moment = records.parse_now(now) if now else None
    stamp = records.utc_stamp(moment) if moment is not None else records.utc_stamp()
    added = []
    for r in rows:
        cell = (r.get("person_id") or "").strip()
        ch = (r.get("channel") or "").strip().lower() or "all"
        cell_keys = set(identity.phone_keys(cell)) | set(identity.email_keys(cell)) | {cell}
        if not (cell_keys & keys) or (lead_id, ch) in have:
            continue
        line = {"timestamp": (r.get("timestamp") or "").strip(), "person_id": lead_id, "channel": ch,
                "keyword_or_text": "the stop on file for %s, tied to this lead when it came in" % cell,
                "processed_at": stamp}
        records.append_csv(path, line)
        have.add((lead_id, ch))
        added.append(line)
    return added


# ---------------------------------------------------------------- reading leads back


def lead_lists(data_dir) -> List[Path]:
    """Every lead list (records.lead_files: open-leads.csv first), without leads/sources.csv."""
    return [p for p in records.lead_files(data_dir) if p.name != "sources.csv"]


def all_leads(data_dir) -> List[Dict[str, str]]:
    """Every lead row with a lead_id, from every lead list, each with "_file" (folder-relative)."""
    out = []
    for f in lead_lists(data_dir):
        for row in records.read_csv(f):
            if not str(row.get("lead_id") or "").strip():
                continue
            r = dict(row)
            r["_file"] = "leads/" + f.name
            out.append(r)
    return out


def _in_range(d: Optional[date], start: Optional[date], end: Optional[date]) -> bool:
    if start is None and end is None:
        return True
    if d is None:
        return False
    return (start is None or d >= start) and (end is None or d <= end)


def _rate(part: int, whole: int) -> str:
    if not whole:
        return ""
    return str((Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _per(spend: Decimal, count: int) -> str:
    if not count:
        return ""
    return money_text(spend / Decimal(count))


# Policy statuses that mean the policy was issued at some point: a sale, even if it later lapsed.
SOLD_POLICY = frozenset(("issued", "in_force", "lapsed", "surrendered", "claim"))
# Lead statuses that say nothing about what happened yet.
NO_OUTCOME = frozenset(("", "new"))


def _outcome_data(data_dir) -> Dict[str, object]:
    """What the touch log and linked clients say about each lead, read once.

    Returns {"touched": set of lead ids with an outgoing touch logged under any of their ids, phones or
    emails, "sold": set of lead ids whose linked client household has a policy that was issued,
    "notes": [plain lines about anything that couldn't be read]}. A touch logged under a phone or email,
    or under the household person id the lead became (source_lead_id), counts for the lead."""
    out = {"touched": set(), "sold": set(), "notes": []}
    try:
        persons = identity.people(data_dir)
    except records.UnreadableFileError:
        persons = None
        out["notes"].append("I couldn't read every client file, so only the lead lists were used to match "
                            "touches, and sales from linked clients weren't counted.")
    if persons is None:
        persons = []
        for row in all_leads(data_dir):
            p = identity.Person()
            lid = str(row.get("lead_id") or "").strip()
            p.ids = [lid]
            p.phones = identity.phone_keys(row.get("phone"))
            p.emails = identity.email_keys(row.get("email"))
            p.records = [{"source": "lead", "file": row.get("_file", ""), "id": lid, "name": ""}]
            persons.append(p)
    by_id: Dict[str, List[int]] = {}
    by_phone: Dict[str, List[int]] = {}
    by_email: Dict[str, List[int]] = {}
    lead_ids_of: List[List[str]] = []
    for i, p in enumerate(persons):
        lead_ids_of.append([r.get("id") for r in p.records if r.get("source") == "lead" and r.get("id")])
        for k in p.ids:
            by_id.setdefault(k, []).append(i)
        for k in p.phones:
            by_phone.setdefault(k, []).append(i)
        for k in p.emails:
            by_email.setdefault(k, []).append(i)
    try:
        touches = records.read_touch_log(data_dir)
    except records.UnreadableFileError:
        touches = []
        out["notes"].append("I couldn't read your touch log, so contacts come from lead statuses only.")
    for row in touches:
        if (row.get("direction") or "").strip().lower() not in ("", "out"):
            continue
        cell = str(row.get("person_id") or "").strip()
        if not cell:
            continue
        hits = set(by_id.get(cell, []))
        for k in identity.phone_keys(cell):
            hits.update(by_phone.get(k, []))
        for k in identity.email_keys(cell):
            hits.update(by_email.get(k, []))
        for i in hits:
            out["touched"].update(lead_ids_of[i])
    for i, p in enumerate(persons):
        if not lead_ids_of[i]:
            continue
        slugs = {Path(r.get("file") or "").parent.name for r in p.records if r.get("source") == "household"}
        for slug in sorted(x for x in slugs if x):
            try:
                pols = records.read_policies(data_dir, slug)
            except (records.UnreadableFileError, OSError):
                continue
            if any(str(pol.get("status") or "").strip().lower() in SOLD_POLICY for pol in pols):
                out["sold"].update(lead_ids_of[i])
                break
    return out


def _scorecard_purchases(rows):
    """Collapse copies of a lead purchase without joining shared phone numbers or separate sources/dates."""
    purchases = {}
    for row in rows:
        name = tuple(" ".join(str(row.get(field) or "").lower().split()) for field in ("first_name", "last_name"))
        contact = (tuple(identity.phone_keys(row.get("phone"))), tuple(identity.email_keys(row.get("email"))))
        bought = importer.parse_date(row.get("date_in") or "")
        if all(name) and any(contact) and bought:
            key = (source_key(row.get("source")), bought, name, contact, parse_money(row.get("cost")))
        else:
            key = (str(row.get("lead_id") or ""),)
        purchases.setdefault(key, []).append(row)
    return list(purchases.values())


def scorecard(data_dir, source=None, date_from: Optional[date] = None, date_to: Optional[date] = None) -> Dict[str, object]:
    """Cost per lead, contact rate, appointment rate, cost per app and cost per sale, per source and in total.

    Spend is the sum of each lead's cost; a lead with a blank cost uses its source's cost_per_lead from
    leads/sources.csv. When any lead in a source still has no cost, that source's cost figures are left
    blank and the leads are counted in "no_cost" (never guessed). Money is to the cent, rates are percent
    to one place. date_from and date_to filter on date_in (a lead with no date_in is left out of a dated
    scorecard).

    Contacted: the lead's status shows they were reached, or the touch log has an outgoing touch under any
    of their ids, phones or emails. A sale: status issued, or the client household the lead became
    (source_lead_id) has a policy that was issued. An app: app_submitted or issued, or a sale.

    Missing outcome data is unknown, never zero (OP07). When every lead in a source still says new (or
    blank) and none has a logged touch, its contact rate is unknown; when none has a status past new, its
    appointment rate and apps are unknown; sales are unknown unless a status or a linked client says
    otherwise. An unknown figure is None (counts) or "" (rates and cost per sale or app), and the row's
    "unknown" lists which ones. The total is known only when every source in it is."""
    sources = read_sources(data_dir)
    outcomes = _outcome_data(data_dir)
    groups: Dict[str, Dict[str, object]] = {}
    order: List[str] = []
    purchases = _scorecard_purchases(all_leads(data_dir))
    duplicates = 0
    for copies in purchases:
        row = copies[0]
        name = " ".join(str(row.get("source") or "").split()) or "(no source)"
        if source and source_key(name) != source_key(source):
            hit = find_source(sources, source)
            if hit is None or source_key(name) not in (source_key(hit.get("name")), source_key(hit.get("source_id"))):
                continue
        if not _in_range(importer.parse_date(row.get("date_in") or ""), date_from, date_to):
            continue
        duplicates += len(copies) - 1
        key = source_key(name)
        if key not in groups:
            groups[key] = {"source": name, "leads": 0, "spend": Decimal("0"), "no_cost": 0, "contacted": 0,
                           "appointments": 0, "apps": 0, "sales": 0, "with_status": 0, "touched": 0,
                           "linked_sales": 0}
            order.append(key)
        g = groups[key]
        g["leads"] += 1
        cost = parse_money(row.get("cost"))
        if cost is None:
            hit = find_source(sources, name)
            cost = parse_money(hit.get("cost_per_lead")) if hit is not None else None
        if cost is None:
            g["no_cost"] += 1
        else:
            g["spend"] += cost
        ids = {str(copy.get("lead_id") or "").strip() for copy in copies}
        statuses = {str(copy.get("status") or "").strip().lower() for copy in copies}
        touched = not ids.isdisjoint(outcomes["touched"])
        linked_sale = not ids.isdisjoint(outcomes["sold"])
        sold = bool(statuses.intersection(SALE)) or linked_sale
        g["with_status"] += bool(statuses.difference(NO_OUTCOME))
        g["touched"] += touched
        g["linked_sales"] += linked_sale and not statuses.intersection(SALE)
        g["contacted"] += bool(statuses.intersection(CONTACTED)) or touched or sold
        g["appointments"] += bool(statuses.intersection(APPOINTMENT)) or sold
        g["apps"] += bool(statuses.intersection(APP)) or sold
        g["sales"] += sold

    def known(g):
        status = g["with_status"] > 0
        return {"contact_rate": status or g["touched"] > 0 or g["linked_sales"] > 0,
                "appointment_rate": status or g["linked_sales"] > 0,
                "sales": status or g["linked_sales"] > 0}

    def finish(g, k, extra=None):
        complete = g["no_cost"] == 0
        spend = g["spend"]
        unknown = [name for name in ("contact_rate", "appointment_rate", "sales") if not k[name]]
        # cost_per_sale stays the last key, so the calibration golden task reads the row the same way.
        return {"source": g["source"], "leads": g["leads"], "no_cost": g["no_cost"],
                "spend": money_text(spend) if complete else "",
                "spend_known": money_text(spend),
                "cost_per_lead": _per(spend, g["leads"]) if complete else "",
                "touched": g["touched"], "unknown": unknown, **(extra or {}),
                "contacted": g["contacted"] if k["contact_rate"] else None,
                "contact_rate_pct": _rate(g["contacted"], g["leads"]) if k["contact_rate"] else "",
                "appointments": g["appointments"] if k["appointment_rate"] else None,
                "appointment_rate_pct": _rate(g["appointments"], g["leads"]) if k["appointment_rate"] else "",
                "apps": g["apps"] if k["sales"] else None,
                "sales": g["sales"] if k["sales"] else None,
                "cost_per_app": _per(spend, g["apps"]) if complete and k["sales"] else "",
                "cost_per_sale": _per(spend, g["sales"]) if complete and k["sales"] else ""}

    rows = []
    for key in order:
        rows.append(finish(groups[key], known(groups[key])))
    rows.sort(key=lambda r: (r["cost_per_sale"] == "", Decimal(r["cost_per_sale"] or "0"), -r["leads"]))
    total = {"source": "all", "leads": 0, "spend": Decimal("0"), "no_cost": 0, "contacted": 0, "appointments": 0,
             "apps": 0, "sales": 0, "with_status": 0, "touched": 0, "linked_sales": 0}
    total_known = {"contact_rate": bool(order), "appointment_rate": bool(order), "sales": bool(order)}
    sales_counted = 0
    for key in order:
        g = groups[key]
        k = known(g)
        for f in ("leads", "spend", "no_cost", "contacted", "appointments", "apps", "sales", "with_status",
                  "touched", "linked_sales"):
            total[f] += g[f]
        for name in total_known:
            total_known[name] = total_known[name] and k[name]
        if k["sales"]:
            sales_counted += g["sales"]
    # sales_known_sources: sales from the sources that have outcomes recorded, when some sources don't (said as
    # "at least").
    t = finish(total, total_known, {"sales_known_sources": sales_counted})
    notes = list(outcomes["notes"])
    if duplicates:
        notes.append("Skipped %d duplicate lead row%s when counting purchases and outcomes." %
                     (duplicates, "" if duplicates == 1 else "s"))
    return {"sources": rows, "total": t, "leaders": rate_leaders(rows), "notes": notes,
            "sale_means": "a lead whose status is issued, or whose linked client household has a policy that was "
                          "issued; an app is app_submitted or issued",
            "unknown_means": "no lead in that source has a status past new, a logged call or text, or a linked "
                             "client with an issued policy, so the figure isn't known yet (it isn't zero)"}


def rate_leaders(rows) -> Dict[str, object]:
    """Which source leads on each rate: {"contact_rate": {"sources": [...], "rate_pct": "68.8"}, "appointment_rate":
    ...}. Compared on the exact fraction, so a tie lists every source that shares the top rate. Needs at least two
    sources with leads and that rate known (one source leads nothing; an unknown rate is never compared); a rate
    nobody has above zero has no leader (iteration 3, eval 3).
    It names who leads, nothing more: never where to spend."""
    from fractions import Fraction
    with_leads = [r for r in rows if r.get("leads")]
    out: Dict[str, object] = {}
    if len(with_leads) < 2:
        return out
    for key, part, pct in (("contact_rate", "contacted", "contact_rate_pct"),
                           ("appointment_rate", "appointments", "appointment_rate_pct")):
        rated = [r for r in with_leads if r.get(part) is not None and key not in (r.get("unknown") or ())]
        if len(rated) < 2:
            continue
        best = max(Fraction(r[part], r["leads"]) for r in rated)
        if best <= 0:
            continue
        top = [r for r in rated if Fraction(r[part], r["leads"]) == best]
        out[key] = {"sources": [r["source"] for r in top], "rate_pct": top[0][pct]}
    return out


# ---------------------------------------------------------------- aged lead revival


def written_consent(data_dir, person, channel: str, wording_rows, today: Optional[date] = None) -> Dict[str, object]:
    """Is there written consent on record for this channel? Uses records.consent_for (the logs win over
    the record, a standing stop makes it revoked), then the same proof test as import: a date, a source
    and a wording id on the agent's list that fits (D19). Returns {"ok", "code", "why", "consent"}."""
    today = today or date.today()
    c = records.consent_for(data_dir, person, channel)
    status = (c.get("status") or "").strip().lower()
    if status in ("revoked", "no"):
        return {"ok": False, "code": "opted_out" if status == "revoked" else "consent_no",
                "why": "Their consent for this channel is %s." % ("revoked by a stop" if status == "revoked" else "no"),
                "consent": c}
    if status != "yes":
        return {"ok": False, "code": "no_consent", "why": "No consent on record for this channel.", "consent": c}
    when = importer.parse_date(c.get("date") or "")
    if when is None or when > today:
        return {"ok": False, "code": "consent_unproven", "why": "Their consent has no readable date.", "consent": c}
    if not str(c.get("source") or "").strip():
        return {"ok": False, "code": "consent_unproven", "why": "Their consent has no source.", "consent": c}
    ref = str(c.get("wording_ref") or "").strip()
    if not ref:
        return {"ok": False, "code": "consent_unproven",
                "why": "Their consent has no written wording, so no revival text or email goes to them, not even from "
                       "your own phone. A call you dial yourself is the only route, and the compliance check decides.",
                "consent": c}
    fit = cdata.wording_fit(wording_rows, ref, when, str(c.get("source") or ""))
    if fit.get("problem"):
        why = {"list_unreadable": "Your consent wording list can't be read.",
               "not_on_list": "%s isn't on your consent wording list." % ref,
               "before_wording": "%s wasn't in use yet when they agreed." % ref,
               "source_mismatch": "%s is listed for other places than where they agreed." % ref}.get(
            fit["problem"], "Their consent wording can't be confirmed.")
        return {"ok": False, "code": "consent_unproven", "why": why, "consent": c}
    text = str((fit.get("row") or {}).get("text") or "").strip()
    if text and channel in _COVERS and channel not in wording_covers(text):
        return {"ok": False, "code": "consent_unproven",
                "why": "%s doesn't say it covers %s." % (ref, {"sms": "texts", "call": "calls", "email": "email"}[channel]),
                "consent": c}
    return {"ok": True, "code": "", "why": "", "consent": c}


# Said word for word in the reply whenever a revival leaves out anyone for consent or offers a call by hand
# (eval 2, iteration 2: the tool said it, the reply dropped it). SKILL.md and the revival reference carry the
# same line; tests check that all three match.
REVIVAL_NO_CONSENT_LINE = (
    "Leads without written consent get no text or email from this revival, not an automated one and not one you "
    "send by hand from your own phone. The only route for them is a call you dial yourself, and each call goes "
    "through the compliance check first (Do Not Call, hours, call limits).")
NO_CONSENT_CODES = ("no_consent", "consent_no", "consent_unproven")


def revival_check_inputs(channel: str) -> Dict[str, object]:
    """What a revival draft is checked with. A revival asks for business, so purpose is marketing in the check
    and on the saved draft alike. send_via follows the route the reply recommends: "phone" when the agent sends
    from their own phone, "crm" when it goes out through a connected send tool. If the agent picks the other
    route, the draft is checked again for that route before it goes."""
    return {"item_type": channel, "purpose": "marketing", "draft_purpose": "marketing",
            "send_via": {"own_phone": "phone", "send_tool": "crm"},
            "rule": "Check with the send_via of the route you recommend, and recheck if the agent picks the other one."}


def revive_select(data_dir, channel: str = "sms", date_from: Optional[date] = None, date_to: Optional[date] = None,
                  older_than_days: Optional[int] = None, source=None, today: Optional[date] = None) -> Dict[str, object]:
    """Pick the aged leads a revival message may go to on this channel: written consent on record for it
    (written_consent), no stop that reaches it, not on the agent's own do-not-call list, and not
    already bought, applied, opted out of everything or a bad number. Everyone else is listed with the
    reason. "by_hand" lists the ones the agent could still call themselves (no stop on calls, not on
    their own do-not-call list, and not on a registry list with no inquiry in the last 3 months and no
    written consent for calls: those are in "dnc_likely_blocked"); each call still goes through the
    compliance check. "by_hand_routes" is always ["call"]: revival offers no text or email by hand.
    "say_in_reply" holds REVIVAL_NO_CONSENT_LINE whenever anyone is left out for consent or is in "by_hand":
    the reply carries it word for word. "check_inputs" says what each draft is checked with."""
    today = today or date.today()
    channel = {"text": "sms", "texts": "sms", "calls": "call", "phone": "call", "e-mail": "email"}.get(
        str(channel or "").strip().lower(), str(channel or "").strip().lower())
    if channel not in records.CHANNELS:
        raise ValueError("channel must be one of: %s" % ", ".join(records.CHANNELS))
    cutoff = today - timedelta(days=int(older_than_days)) if older_than_days is not None else None
    if cutoff is not None:
        date_to = min(date_to, cutoff) if date_to is not None else cutoff
    sources = read_sources(data_dir)
    wording_rows = cdata.consent_wording_rows(data_dir)
    zone = records._zone(records.agent_zone_name(data_dir))
    selected, not_selected = [], []
    for row in all_leads(data_dir):
        lid = str(row.get("lead_id") or "").strip()
        name = " ".join(str(row.get(k) or "").strip() for k in ("first_name", "last_name")).strip() or lid
        src = " ".join(str(row.get("source") or "").split())
        if source:
            hit = find_source(sources, source)
            keys = {source_key(source)}
            if hit is not None:
                keys |= {source_key(hit.get("name")), source_key(hit.get("source_id"))}
            if source_key(src) not in keys:
                continue
        d = importer.parse_date(row.get("date_in") or "")
        entry = {"lead_id": lid, "name": name, "date_in": d.isoformat() if d else "", "source": src,
                 "file": row.get("_file", ""), "state": str(row.get("state") or "").strip().upper()}
        if (date_from is not None or date_to is not None) and d is None:
            not_selected.append(dict(entry, code="no_date", why="No inquiry date, so I can't tell how old this lead is."))
            continue
        if not _in_range(d, date_from, date_to):
            continue  # not in the window asked for: not part of this revival at all
        status = str(row.get("status") or "").strip().lower()
        if status in NOT_REVIVED:
            not_selected.append(dict(entry, code="status_" + status, why=NOT_REVIVED_WHY[status]))
            continue
        person = records.get_person(data_dir, person_id=lid) or {"person_id": lid, "phone": row.get("phone"),
                                                                 "email": row.get("email")}
        who = records.person_for(data_dir, person)
        st = records.opt_out_status(data_dir, channel, who, zone=zone)
        dnc = identity.stricter_dnc([str(person.get("dnc_status") or ""), str(row.get("dnc_status") or "")])
        call_st = records.opt_out_status(data_dir, "call", who, zone=zone) if channel != "call" else st
        callable_ = bool(not call_st["marketing"] and dnc != "internal" and identity.phone_keys(row.get("phone")))
        if callable_ and dnc in REGISTRY_DNC:
            recent = d is not None and 0 <= (today - d).days <= INQUIRY_WINDOW_DAYS
            if not recent and not written_consent(data_dir, person, "call", wording_rows, today)["ok"]:
                callable_ = False
                entry["dnc_check"] = "likely_blocked"
        entry["callable_by_hand"] = callable_
        entry["dnc_status"] = dnc or ""
        if st["marketing"]:
            not_selected.append(dict(entry, code="opted_out", why=st.get("note") or "They opted out."))
            continue
        if dnc == "internal" and channel in ("sms", "call", "whatsapp"):
            not_selected.append(dict(entry, code="dnc_internal", why="They're on your own do-not-call list."))
            continue
        reach = identity.email_keys(row.get("email")) if channel == "email" else identity.phone_keys(row.get("phone"))
        if not reach:
            not_selected.append(dict(entry, code="no_email" if channel == "email" else "no_phone",
                                     why="No %s on file to send to." % ("email" if channel == "email" else "phone number")))
            continue
        wc = written_consent(data_dir, person, channel, wording_rows, today)
        if not wc["ok"]:
            not_selected.append(dict(entry, code=wc["code"], why=wc["why"]))
            continue
        c = wc["consent"]
        selected.append(dict(entry, consent={"date": c.get("date", ""), "source": c.get("source", ""),
                                             "wording_ref": c.get("wording_ref", "")}))
    by_hand = [{k: e[k] for k in ("lead_id", "name", "date_in", "source", "state", "dnc_status")}
               for e in not_selected if e.get("callable_by_hand")]
    left_out_for_consent = [e["lead_id"] for e in not_selected if e.get("code") in NO_CONSENT_CODES]
    say = [REVIVAL_NO_CONSENT_LINE] if (by_hand or left_out_for_consent) else []
    return {"channel": channel, "selected": selected, "selected_ids": [e["lead_id"] for e in selected],
            "not_selected": not_selected, "by_hand": by_hand, "by_hand_routes": ["call"],
            "say_in_reply": say, "check_inputs": revival_check_inputs(channel),
            "dnc_likely_blocked": [e["lead_id"] for e in not_selected if e.get("dnc_check") == "likely_blocked"],
            "window": {"from": date_from.isoformat() if date_from else "", "to": date_to.isoformat() if date_to else ""}}


# ---------------------------------------------------------------- score


def score_leads(data_dir, today: Optional[date] = None, licensed_states=None) -> List[Dict[str, object]]:
    """A simple 0 to 100 score for every open lead (not bought, applied, opted out or a bad number), with
    the reasons, highest first. Fresh inquiries, a phone, texting consent proven, a state the agent is
    licensed in, a new status and a stated product each add points (SCORE_POINTS). A lead in a state the
    agent isn't licensed in is flagged, never dropped."""
    today = today or date.today()
    states = {str(s).strip().upper() for s in (licensed_states or []) if str(s).strip()}
    wording_rows = cdata.consent_wording_rows(data_dir)
    out = []
    for row in all_leads(data_dir):
        status = str(row.get("status") or "").strip().lower()
        if status in NOT_REVIVED or status == "not_interested":
            continue
        lid = str(row.get("lead_id") or "").strip()
        points, why = 0, []
        d = importer.parse_date(row.get("date_in") or "")
        if d is not None:
            age = (today - d).days
            if 0 <= age <= 1:
                points += SCORE_POINTS["fresh_1_day"]
                why.append("asked in the last day")
            elif 0 <= age <= 7:
                points += SCORE_POINTS["fresh_7_days"]
                why.append("asked this week")
            elif 0 <= age <= 30:
                points += SCORE_POINTS["fresh_30_days"]
                why.append("asked this month")
        if identity.phone_keys(row.get("phone")):
            points += SCORE_POINTS["phone"]
            why.append("has a phone")
        if identity.email_keys(row.get("email")):
            points += SCORE_POINTS["email"]
            why.append("has an email")
        person = records.get_person(data_dir, person_id=lid) or {"person_id": lid}
        if written_consent(data_dir, person, "sms", wording_rows, today)["ok"]:
            points += SCORE_POINTS["texting_consent"]
            why.append("texting consent on record")
        st = str(row.get("state") or "").strip().upper()
        flag = ""
        if st and states:
            if st in states:
                points += SCORE_POINTS["licensed_state"]
                why.append("in a state you're licensed in")
            else:
                flag = "not licensed in %s" % st
        if status in ("", "new"):
            points += SCORE_POINTS["status_new"]
            why.append("not contacted yet")
        if str(row.get("product_interest") or "").strip():
            points += SCORE_POINTS["product_interest"]
            why.append("said what they want")
        name = " ".join(str(row.get(k) or "").strip() for k in ("first_name", "last_name")).strip() or lid
        out.append({"lead_id": lid, "name": name, "score": min(points, 100), "reasons": why, "flag": flag,
                    "status": status or "new"})
    out.sort(key=lambda e: (-e["score"], e["lead_id"]))
    return out
