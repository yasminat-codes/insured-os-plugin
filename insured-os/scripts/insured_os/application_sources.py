"""The application helper's view of the shared carrier catalog (contract C04, requirement OP09).

There is one catalog: `carriers/catalog.jsonl`, written and read through `insured_os.carriers` (case-tracker's
module and `ios_carriers.py`). This adapter only reads it, and turns each document into what the checklist
needs: which fields the cited material allows or requires, with the page it says so on, and whether a person
reviewed it and it's current. It never writes to the catalog and never makes up a carrier rule.

- Only documents the agent allowed for the checklist (`permitted_use` includes "preflight") are used.
- A fact without a page or section ("where") can't be cited, so it never flags or requires anything.
- Freshness comes from `carriers.freshness`: an older version counts as replaced only once its replacement is
  reviewed and in effect; a version not in effect yet never flags, requires or conflicts (it's "upcoming").
- Catalog fact names map to checklist fields (`billing_modes` is the billing mode). Values keep the carrier's
  own spelling: "monthly_eft" is never folded into plain "monthly"; the checklist settles that detail.
"""

import re
from datetime import date
from typing import Dict, Iterable, List, Optional

from . import carriers

DEFAULT_STALE_AFTER_DAYS = carriers.REVIEW_DAYS
USE = "preflight"
# States that can still say something about a field: shown, compared, and (when current) relied on.
LIVE_STATES = ("current", "unreviewed", "stale")
STATE_WORDS = {
    "current": "reviewed and current",
    "unreviewed": "not reviewed yet",
    "stale": "past its check date",
    "expired": "expired",
    "superseded": "replaced by a newer reviewed version",
    "retired": "withdrawn",
    "not_yet_effective": "not in effect yet",
}
# Catalog fact name -> checklist field.
KEY_TO_FIELD = {"billing_modes": "billing_mode", "payment_methods": "payment_method", "face_amounts": "face_amount"}
CatalogError = carriers.CatalogError


def _s(value) -> str:
    return "" if value is None else str(value).strip()


def norm_value(field: str, value) -> str:
    """One spelling per value ("Annually" -> "annual", "semi-annual" -> "semi_annual"). Qualified modes like
    monthly_eft stay as they are."""
    s = re.sub(r"[^a-z0-9]+", "_", _s(value).lower()).strip("_")
    if field in ("billing_mode", "mode"):
        for words, canon in ((("semi_annual", "semiannual", "semi_annually", "semiannually", "biannual"), "semi_annual"),
                             (("annual", "annually", "yearly"), "annual"),
                             (("quarterly", "quarter"), "quarterly"),
                             (("monthly", "month"), "monthly")):
            if s in words:
                return canon
        if s in ("monthly_bank_draft", "monthly_ach", "monthly_eft", "monthly_pac"):
            return "monthly_eft"
    return s


def words(value) -> str:
    return _s(value).replace("_", " ")


def _state(fresh: str) -> str:
    return "retired" if fresh == "withdrawn" else fresh


def _title(rec: Dict[str, object]) -> str:
    t = _s(rec.get("title")) or "a carrier guide"
    v = _s(rec.get("version"))
    return "%s (version %s)" % (t, v) if v else t


def describe(rec: Dict[str, object]) -> str:
    return "%s, %s" % (_s(rec.get("carrier")), _title(rec))


def _facts(entry: Dict[str, object]) -> List[Dict[str, object]]:
    """The checklist's facts from one catalog document: only cited ones."""
    out: List[Dict[str, object]] = []
    meta = entry.get("fact_meta") or {}
    for key, values in sorted((entry.get("facts") or {}).items()):
        m = meta.get(key) or {}
        where = _s(m.get("where"))
        if not where:
            continue  # can't be cited: never flags or requires anything
        if key == "required_fields":
            for v in values or []:
                out.append({"field": _s(v), "required": True, "where": where})
            continue
        field = KEY_TO_FIELD.get(key, key)
        if m.get("required"):
            out.append({"field": field, "required": True, "where": where})
        if values:
            out.append({"field": field, "allowed": [norm_value(field, v) for v in values], "where": where})
    return out


def convert(entry: Dict[str, object], today: date, cat: Dict[str, Dict[str, object]],
            stale_after_days: int = DEFAULT_STALE_AFTER_DAYS) -> Dict[str, object]:
    st = _state(carriers.freshness(entry, today, stale_after_days, cat))
    return {"source_id": _s(entry.get("doc_id")), "carrier": _s(entry.get("carrier")),
            "product": _s(entry.get("product")), "product_name": _s(entry.get("product_name")),
            "title": _s(entry.get("title")), "version": _s(entry.get("version")),
            "effective_date": _s(entry.get("effective_date")), "reviewed_by": _s(entry.get("reviewed_by")),
            "reviewed_on": _s(entry.get("reviewed_on")), "next_check": _s(entry.get("next_check")),
            "state": st, "state_words": STATE_WORDS.get(st, st), "facts": _facts(entry)}


def sources_in(cat: Dict[str, Dict[str, object]], carrier: str, product_type: str, product_name: str, state: str,
               today: date, stale_after_days: int = DEFAULT_STALE_AFTER_DAYS) -> List[Dict[str, object]]:
    """Documents in scope for one application, from a catalog already read (newest line per doc_id)."""
    out = []
    for e in cat.values():
        if not carriers._in_scope(e, carrier, product_type, state, "", product_name):
            continue
        if not carriers._allowed(e, USE):
            continue
        out.append(convert(e, today, cat, stale_after_days))
    return out


def sources_for(data_dir, carrier: str, product_type: str, product_name: str, state: str,
                today: Optional[date] = None, stale_after_days: int = DEFAULT_STALE_AFTER_DAYS) -> List[Dict[str, object]]:
    return sources_in(carriers.read_catalog(data_dir), carrier, product_type, product_name, state,
                      today or date.today(), stale_after_days)


def catalog_from_lines(lines: Iterable[Dict[str, object]]) -> Dict[str, Dict[str, object]]:
    """An in-memory catalog from catalog lines (for the no-folder check), newest line per doc_id."""
    out: Dict[str, Dict[str, object]] = {}
    for obj in lines or []:
        if isinstance(obj, dict) and obj.get("doc_id"):
            out[str(obj["doc_id"])] = obj
    return out


def _fact_key(fact: Dict[str, object]) -> tuple:
    return tuple(sorted(fact.get("allowed") or []))


def conflicts(sources: Iterable[Dict[str, object]]) -> List[Dict[str, object]]:
    """Fields where two live documents in scope (current, unreviewed or stale; never replaced, withdrawn,
    expired or not yet in effect) say different things. The sources are already scoped to one carrier,
    product and state."""
    by_field: Dict[str, List[Dict[str, object]]] = {}
    for src in sources:
        if src.get("state") not in LIVE_STATES:
            continue
        for fact in src.get("facts") or []:
            if "allowed" in fact:
                by_field.setdefault(fact["field"], []).append({"source": src, "fact": fact})
    out = []
    for field, seen in sorted(by_field.items()):
        if len({_fact_key(x["fact"]) for x in seen}) > 1:
            out.append({"field": field, "sources": [
                {"source_id": x["source"]["source_id"], "title": describe(x["source"]), "state": x["source"]["state"],
                 "where": x["fact"].get("where"), "allowed": x["fact"].get("allowed")} for x in seen]})
    return out


def upcoming(sources: Iterable[Dict[str, object]]) -> List[str]:
    """Plain lines for versions not in effect yet ("a new version takes effect on <date>")."""
    return ["A new version, %s, takes effect on %s." % (describe(s), s.get("effective_date") or "a later date")
            for s in sources if s.get("state") == "not_yet_effective"]


def list_text_free(items: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """A short view for the reply: no file paths or hashes."""
    return [{"source_id": i["source_id"], "what": describe(i), "state": i.get("state"),
             "state_words": i.get("state_words"), "reviewed_by": _s(i.get("reviewed_by")),
             "reviewed_on": _s(i.get("reviewed_on")), "next_check": _s(i.get("next_check"))} for i in items]
