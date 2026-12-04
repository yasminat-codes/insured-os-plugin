"""The shared carrier reference catalog (contract C04, requirement OP09).

One list of the carrier material the agent is allowed to rely on: underwriting guides, product guides,
forms lists, billing rules and requirement lists, each with where it came from, which version it is, when
it took effect, who reviewed it and whether it's still current. case-tracker and application-helper read it
through this module; the carrier-library skill (Core 1.x) will maintain the same records later.

File: <data folder>/carriers/catalog.jsonl. Add-only, one JSON object per line, the newest line per doc_id
wins, so a replaced guide keeps its history and an interrupted save never loses the original line (a
half-written line is skipped, never trusted).

  {"doc_id", "recorded_at", "carrier", "product", "states", "doc_type", "title", "version",
   "effective_date", "retrieved_date", "source", "sha256", "reviewed_by", "reviewed_on", "expires_on",
   "status", "superseded_by", "permitted_use", "facts", "note"}

- doc_id comes from the document itself (its sha256 when there is a file or hash, else its source, version
  and scope), so adding the same guide twice gives the same item, never a second one.
- facts are only what the cited document says, typed in by a person from that document (for example
  {"billing_modes": ["annual", "monthly_eft"]}). This module never makes up a carrier rule, an underwriting
  rule, a turnaround time or a commission rate, and a lookup with nothing behind it says so.
- Freshness: superseded, expired (past expires_on), unreviewed (no reviewer or review date), stale (reviewed
  longer ago than review_days) or current. Only current material can confirm anything; the rest is shown
  with its label and can't establish completeness.
- Two current documents for the same carrier, product, document type and state that disagree are a
  conflict: a lookup returns the question and both sources, never a winner.

No client data ever goes in here.
"""

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import records

CATALOG = Path("carriers") / "catalog.jsonl"
DOC_TYPES = ("underwriting_guide", "product_guide", "forms_list", "billing_rules", "requirements_list",
             "state_rules", "field_map", "other")
# The shared fact vocabulary. Keys and values are kept exactly as the document says them (normalised to
# lower_snake): "monthly_eft" (bank draft) is never folded into "monthly". check_value says when a value is
# only part of a listed one ("monthly" against "monthly_eft") so the caller settles the detail.
FACT_KEYS = {"billing_modes": "annual, semi_annual, quarterly, monthly_eft, monthly_direct, ...",
             "required_forms": "form names or numbers the carrier lists", "issue_ages": "ranges like 18_80",
             "face_amounts": "ranges", "states": "two-letter codes", "required_fields": "application fields"}
USES = ("reference", "preflight", "case_requirements")
REVIEW_DAYS = 365  # material reviewed longer ago than this shows as stale (a default the agent can change)
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_STATE = re.compile(r"^[A-Z]{2}$")


class CatalogError(ValueError):
    """Something the catalog won't record, with the reason in plain words."""


def catalog_path(data_dir) -> Path:
    return Path(data_dir) / CATALOG


def _day(value) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _check_day(value, field: str) -> str:
    text = str(value or "").strip()
    if text and _day(text) is None:
        raise CatalogError("%s has to be a date like 2026-11-15, or left blank when it isn't known." % field)
    return text[:10] if text else ""


def _norm(value) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _norm_carrier(value) -> str:
    return " ".join(str(value or "").split())


def _states(value) -> List[str]:
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = re.split(r"[,\s;]+", str(value or ""))
    out = sorted({s.strip().upper() for s in items if s and s.strip()})
    for s in out:
        if s != "ALL" and not _STATE.match(s):
            raise CatalogError("States are two-letter codes like PA or TX (or leave it blank for every state).")
    return [] if "ALL" in out else out


def _facts(value) -> Dict[str, List[str]]:
    if not value:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise CatalogError("Facts are a JSON object, like {\"billing_modes\": [\"annual\", \"monthly_eft\"]}.")
    if not isinstance(value, dict):
        raise CatalogError("Facts are a JSON object, like {\"billing_modes\": [\"annual\", \"monthly_eft\"]}.")
    out: Dict[str, List[str]] = {}
    for k, v in value.items():
        key = _norm(k)
        if not _KEY.match(key):
            raise CatalogError("A fact name is a short word or two, like billing_modes.")
        if isinstance(v, dict):  # {"values": [...], "where": "page 4"} or {"required": true, "where": "page 2"}
            v = v.get("values") or []
        vals = v if isinstance(v, (list, tuple)) else [v]
        out[key] = sorted({_norm(x) for x in vals if _norm(x)})
    return out


def _fact_meta(value) -> Dict[str, Dict[str, object]]:
    """Per-fact citation and required flag, from facts given as {"values": [...], "where": "page 4"} or
    {"required": true, "where": "page 2"}. A plain list has no citation (it shows as "can't cite")."""
    if not value:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    out: Dict[str, Dict[str, object]] = {}
    if not isinstance(value, dict):
        return out
    for k, v in value.items():
        if isinstance(v, dict):
            m: Dict[str, object] = {}
            where = " ".join(str(v.get("where") or "").split())[:80]
            if where:
                m["where"] = where
            if v.get("required") is True:
                m["required"] = True
            if m:
                out[_norm(k)] = m
    return out


def _now_iso(now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_lines(data_dir) -> List[Dict[str, object]]:
    p = catalog_path(data_dir)
    out: List[Dict[str, object]] = []
    if not p.is_file():
        return out
    for n, raw in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            if raw.startswith("{") and not raw.endswith("}"):
                continue  # a torn line from an interrupted save (cut off before its end): skipped, never trusted
            raise CatalogError("Line %d of your carrier list can't be read, and it isn't a save that was cut "
                               "off. I won't answer from a list that may be damaged. Restore it from a backup "
                               "or ask for help." % n)
        if isinstance(obj, dict) and obj.get("doc_id"):
            out.append(obj)
    return out


def torn_lines(data_dir) -> int:
    """How many torn lines (interrupted saves) the list has; they're skipped. Say it when it isn't 0."""
    p = catalog_path(data_dir)
    if not p.is_file():
        return 0
    n = 0
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        raw = raw.strip()
        if raw.startswith("{") and not raw.endswith("}"):
            try:
                json.loads(raw)
            except ValueError:
                n += 1
    return n


def read_catalog(data_dir) -> Dict[str, Dict[str, object]]:
    """The current record of every document, newest line per doc_id."""
    out: Dict[str, Dict[str, object]] = {}
    for obj in read_lines(data_dir):
        out[str(obj["doc_id"])] = obj
    return out


def _append(data_dir, obj: Dict[str, object]) -> None:
    from . import paths
    p = catalog_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, sort_keys=True, ensure_ascii=False) + "\n"
    with paths.file_lock(p):
        needs_nl = False
        if p.is_file() and p.stat().st_size > 0:
            with open(p, "rb") as fh:
                fh.seek(-1, 2)
                needs_nl = fh.read(1) not in (b"\n", b"\r")
        with open(p, "a", encoding="utf-8", newline="") as fh:
            fh.write(("\n" if needs_nl else "") + line)


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def doc_id_for(sha256: str = "", source: str = "", version: str = "", carrier: str = "", product: str = "",
               doc_type: str = "") -> str:
    if sha256:
        raw = "sha256:" + sha256.strip().lower()
    else:
        raw = "|".join([source.strip(), version.strip(), _norm(carrier), _norm(product), _norm(doc_type)])
    return "CS-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def freshness(entry: Dict[str, object], today: date, review_days: int = REVIEW_DAYS,
              catalog: Optional[Dict[str, Dict[str, object]]] = None, _seen=None) -> str:
    """superseded, withdrawn, expired, not_yet_effective, unreviewed, stale or current. With the catalog
    given, an older version counts as replaced only once its replacement is reviewed and in effect; until
    then it stands on its own dates."""
    if str(entry.get("status") or "active") == "superseded":
        seen = set(_seen or ()) | {str(entry.get("doc_id") or "")}
        nid = str(entry.get("superseded_by") or "")
        new = (catalog or {}).get(nid)
        if nid in seen:
            return "unreviewed"  # a loop of replacements (A replaces B replaces A): neither can confirm
        if catalog is None or new is None or freshness(new, today, review_days, catalog, seen) in ("current", "stale",
                                                                                                 "superseded"):
            return "superseded"
    if str(entry.get("status") or "active") == "withdrawn":
        return "withdrawn"
    exp = _day(entry.get("expires_on"))
    if exp is not None and exp < today:
        return "expired"
    eff = _day(entry.get("effective_date"))
    if eff is not None and eff > today:
        return "not_yet_effective"
    reviewed = _day(entry.get("reviewed_on"))
    if not entry.get("reviewed_by") or reviewed is None:
        return "unreviewed"
    if reviewed < today - timedelta(days=review_days):
        return "stale"
    nxt = _day(entry.get("next_check"))
    if nxt is not None and nxt < today:
        return "stale"
    return "current"


LABELS = {"current": "current, reviewed", "stale": "stale (reviewed a long time ago)",
          "unreviewed": "not reviewed yet", "expired": "expired", "superseded": "replaced by a newer version",
          "withdrawn": "withdrawn", "not_yet_effective": "not in effect yet"}


def _cite(entry: Dict[str, object], today: date, review_days: int,
          catalog: Optional[Dict[str, Dict[str, object]]] = None) -> Dict[str, object]:
    f = freshness(entry, today, review_days, catalog)
    return {"doc_id": entry.get("doc_id"), "carrier": entry.get("carrier"), "product": entry.get("product") or "",
            "product_name": entry.get("product_name") or "", "next_check": entry.get("next_check") or "",
            "doc_type": entry.get("doc_type"), "title": entry.get("title") or "", "version": entry.get("version") or "",
            "effective_date": entry.get("effective_date") or "", "reviewed_on": entry.get("reviewed_on") or "",
            "freshness": f, "label": LABELS.get(f, f), "can_confirm": f == "current"}


def add_source(data_dir, carrier: str, doc_type: str, source: str, title: str = "", version: str = "",
               product: str = "", states=None, effective_date: str = "", retrieved_date: str = "",
               sha256: str = "", file: str = "", reviewed_by: str = "", reviewed_on: str = "",
               expires_on: str = "", permitted_use=None, facts=None, note: str = "",
               now: Optional[datetime] = None, dry_run: bool = False, product_name: str = "",
               next_check: str = "") -> Dict[str, object]:
    """Add one authorized carrier document. The same document twice is the same item."""
    carrier = _norm_carrier(carrier)
    if not carrier:
        raise CatalogError("Which carrier is this from? A catalog item needs the carrier's name.")
    dt = _norm(doc_type)
    if dt not in DOC_TYPES:
        raise CatalogError("The document type is one of: %s." % ", ".join(DOC_TYPES))
    source = str(source or "").strip()
    if not source and not file:
        raise CatalogError("Where did this come from? Give the file or the carrier's web address, so the "
                           "source behind every answer can be shown.")
    if file:
        fp = Path(file)
        if not fp.is_absolute():
            fp = Path(data_dir) / fp
        if not fp.is_file():
            raise CatalogError("I can't find that file to read its fingerprint.")
        sha256 = file_sha256(fp)
        if not source:
            try:
                source = str(fp.resolve().relative_to(Path(data_dir).resolve()))
            except ValueError:
                source = fp.name
    sha256 = str(sha256 or "").strip().lower()
    if sha256 and not re.match(r"^[0-9a-f]{64}$", sha256):
        raise CatalogError("A sha256 fingerprint is 64 letters and numbers (0-9, a-f).")
    uses = [_norm(u) for u in (permitted_use or ["reference"])]
    for u in uses:
        if u not in USES:
            raise CatalogError("Permitted use is one or more of: %s." % ", ".join(USES))
    if note:
        from .followups import check_private, FollowUpError
        try:
            check_private(note, "catalog note")
        except FollowUpError as exc:
            raise CatalogError(str(exc))
    _no_client_data(data_dir, {"title": title, "source": source, "note": note, "facts": _raw_facts(facts),
                               "product name": product_name})
    entry = {"carrier": carrier, "product": _norm(product), "states": _states(states), "doc_type": dt,
             "title": " ".join(str(title or "").split())[:160], "version": str(version or "").strip()[:40],
             "effective_date": _check_day(effective_date, "The effective date"),
             "retrieved_date": _check_day(retrieved_date, "The date you got it"),
             "source": source[:300], "sha256": sha256,
             "reviewed_by": " ".join(str(reviewed_by or "").split())[:80],
             "reviewed_on": _check_day(reviewed_on, "The review date"),
             "expires_on": _check_day(expires_on, "The expiry date"), "status": "active", "superseded_by": "",
             "permitted_use": sorted(set(uses)), "facts": _facts(facts), "note": " ".join(str(note or "").split())[:200]}
    meta = _fact_meta(facts)
    if meta:
        entry["fact_meta"] = meta
    if _s_clean(product_name):
        entry["product_name"] = _s_clean(product_name)[:80]
    if next_check:
        entry["next_check"] = _check_day(next_check, "The next check date")
    if bool(entry["reviewed_by"]) != bool(entry["reviewed_on"]):
        raise CatalogError("A review needs both who reviewed it and the date they did.")
    did = doc_id_for(sha256, source, entry["version"], carrier, entry["product"], dt)
    current = read_catalog(data_dir).get(did)
    if current is not None:
        diffs = [k for k in ("facts", "fact_meta", "states", "effective_date", "expires_on", "title", "product_name", "next_check")
                 if entry.get(k) and entry.get(k) != current.get(k)]
        if diffs:
            return {"result": "differs_from_file", "written": 0, "doc_id": did, "differs": diffs,
                    "message": "That document is already in your carrier list, with different %s. Nothing was "
                               "saved. If the new details are the right reading of it, record them with the "
                               "correct command (the old reading stays in the history)." % ", ".join(
                                   d.replace("_", " ") for d in diffs)}
        return {"result": "already_on_file", "written": 0, "doc_id": did,
                "message": "That document is already in your carrier list, so it wasn't added again."}
    entry = dict(entry, doc_id=did, recorded_at=_now_iso(now))
    if not dry_run:
        _append(data_dir, entry)
    out = {"result": "added", "written": 0 if dry_run else 1, "dry_run": dry_run, "doc_id": did,
           "unreviewed": not entry["reviewed_by"]}
    if dry_run:
        out["entry"] = entry
        out["preview"] = preview_words(entry)
    return out


def preview_words(entry: Dict[str, object]) -> str:
    """What a save would record, in plain words, for the agent's okay."""
    bits = [entry.get("carrier") or "", (entry.get("product") or "every product").replace("_", " ")]
    if entry.get("product_name"):
        bits.append(str(entry["product_name"]))
    if entry.get("version"):
        bits.append("version %s" % entry["version"])
    if entry.get("states"):
        bits.append("for %s" % ", ".join(entry["states"]))
    if entry.get("effective_date"):
        bits.append("in effect from %s" % entry["effective_date"])
    facts = "; ".join("%s: %s" % (k.replace("_", " "), _words(v)) for k, v in (entry.get("facts") or {}).items())
    review = ("reviewed by %s on %s" % (entry["reviewed_by"], entry["reviewed_on"]) if entry.get("reviewed_by")
              else "not reviewed yet")
    return "%s (%s)%s, %s." % (entry.get("title") or str(entry.get("doc_type") or "").replace("_", " "),
                               ", ".join(b for b in bits if b), (". " + facts) if facts else "", review)


def _raw_facts(value) -> str:
    """The facts as typed, before normalising, so a private number can't hide behind underscores."""
    if isinstance(value, str):
        return value
    try:
        return " ".join(str(x) for v in (value or {}).values() for x in (v if isinstance(v, (list, tuple)) else [v]))
    except AttributeError:
        return str(value)


def _s_clean(v) -> str:
    return " ".join(str(v or "").split())


def _no_client_data(data_dir, fields: Dict[str, str]) -> None:
    """No client data in the catalog: no private number (SSN, policy, bank, ID) and no client's name in the
    title, source, note or facts. Health words are allowed: an underwriting guide is about conditions, not
    about a person."""
    from .compliance import content
    names = []
    try:
        for p in records.iter_household_people(data_dir) + records.iter_lead_people(data_dir):
            first, last = str(p.get("first_name") or "").strip(), str(p.get("last_name") or "").strip()
            if len(first) > 1 and len(last) > 1:
                names.append((first.lower(), last.lower()))
    except Exception:  # noqa: BLE001  unreadable records never let a name through unchecked elsewhere
        pass
    for field, text in fields.items():
        t = str(text or "")
        if not t.strip():
            continue
        _fixed, found = content.scan_sensitive(t, "sms")
        if any(f.get("severity") in ("blocked", "fixed") for f in found):
            raise CatalogError("The %s has a number that has to stay private (a policy, Social Security, bank or "
                               "ID number). The carrier list holds carrier material only, never client data."
                               % field)
        low = " ".join(re.findall(r"[a-z'’-]+", t.lower()))
        for first, last in names:
            if re.search(r"\b%s\b" % re.escape(first), low) and re.search(r"\b%s\b" % re.escape(last), low):
                raise CatalogError("The %s names one of your clients or leads. The carrier list holds carrier "
                                   "material only, never client data." % field)


def _update(data_dir, doc_id: str, now, dry_run, **changes) -> Dict[str, object]:
    cur = read_catalog(data_dir).get(doc_id)
    if cur is None:
        raise CatalogError("There's no document %s in your carrier list." % doc_id)
    new = dict(cur, recorded_at=_now_iso(now), **changes)
    if all(cur.get(k) == v for k, v in changes.items()):
        return {"result": "unchanged", "written": 0, "doc_id": doc_id}
    if not dry_run:
        _append(data_dir, new)
    return {"result": "updated", "written": 0 if dry_run else 1, "doc_id": doc_id, "dry_run": dry_run}


def record_review(data_dir, doc_id: str, reviewed_by: str, reviewed_on: str, now=None, dry_run=False):
    who = " ".join(str(reviewed_by or "").split())[:80]
    if not who:
        raise CatalogError("Who reviewed it? A review needs a person's name or role.")
    on = _check_day(reviewed_on, "The review date") or ""
    if not on:
        raise CatalogError("When was it reviewed? A review needs both who reviewed it and the date they did.")
    return _update(data_dir, doc_id, now, dry_run, reviewed_by=who, reviewed_on=on)


def correct_facts(data_dir, doc_id: str, facts, reviewed_by: str = "", reviewed_on: str = "", now=None,
                  dry_run=False) -> Dict[str, object]:
    """A corrected reading of a document already on file: the new facts replace the old ones (the old line
    stays in the file's history, and corrected_from keeps them). Unless a review is given with it, the
    corrected document is unreviewed again, so it can't confirm anything until someone checks it."""
    cur = read_catalog(data_dir).get(doc_id)
    if cur is None:
        raise CatalogError("There's no document %s in your carrier list." % doc_id)
    new = _facts(facts)
    if not new:
        raise CatalogError("Give the corrected facts, as JSON, only what the document itself says.")
    _no_client_data(data_dir, {"facts": _raw_facts(facts)})
    who = " ".join(str(reviewed_by or "").split())[:80]
    on = _check_day(reviewed_on, "The review date") or ""
    if bool(who) != bool(on):
        raise CatalogError("A review needs both who reviewed it and the date they did.")
    if new == cur.get("facts"):
        return {"result": "unchanged", "written": 0, "doc_id": doc_id}
    return _update(data_dir, doc_id, now, dry_run, facts=new, corrected_from=cur.get("facts") or {},
                   fact_meta=_fact_meta(facts), reviewed_by=who, reviewed_on=on)


def supersede(data_dir, old_id: str, new_id: str, now=None, dry_run=False):
    cat = read_catalog(data_dir)
    if new_id not in cat:
        raise CatalogError("Add the newer version first; there's no document %s yet." % new_id)
    if old_id == new_id:
        raise CatalogError("A document can't replace itself.")
    if old_id not in cat:
        raise CatalogError("There's no document %s in your carrier list." % old_id)
    nxt, seen = new_id, set()
    while nxt and nxt not in seen:  # refuse a loop: the newer one was itself replaced by the older one
        if nxt == old_id:
            raise CatalogError("That one was already marked as replaced by the other. Which one is current? "
                               "Put it back with restore first, then mark the older one replaced.")
        seen.add(nxt)
        e = cat.get(nxt) or {}
        nxt = str(e.get("superseded_by") or "") if str(e.get("status") or "") == "superseded" else ""
    return _update(data_dir, old_id, now, dry_run, status="superseded", superseded_by=new_id)


def restore(data_dir, doc_id: str, now=None, dry_run=False) -> Dict[str, object]:
    """Undo a replacement or a withdrawal: the document is active again (its history stays in the file)."""
    cur = read_catalog(data_dir).get(doc_id)
    if cur is None:
        raise CatalogError("There's no document %s in your carrier list." % doc_id)
    return _update(data_dir, doc_id, now, dry_run, status="active", superseded_by="")


def _in_scope(entry: Dict[str, object], carrier: str, product: str, state: str, doc_type: str,
              product_name: str = "") -> bool:
    if _norm(entry.get("carrier")) != _norm(carrier):
        return False
    ep = str(entry.get("product") or "")
    if product and ep and ep != _norm(product):
        return False
    en = _norm(entry.get("product_name"))
    if product_name and en and en != _norm(product_name):
        return False  # a Term 20 guide never scopes a Term 30 case
    if doc_type and entry.get("doc_type") != _norm(doc_type):
        return False
    st = entry.get("states") or []
    if state and st and state.upper() not in st:
        return False
    return True


def _allowed(entry: Dict[str, object], use: str) -> bool:
    return not use or _norm(use) in (entry.get("permitted_use") or ["reference"])


def sources_for(data_dir, carrier: str, product: str = "", state: str = "", doc_type: str = "",
                today: Optional[date] = None, review_days: int = REVIEW_DAYS, use: str = "",
                product_name: str = "") -> List[Dict[str, object]]:
    today = today or date.today()
    cat = read_catalog(data_dir)
    return [_cite(e, today, review_days, cat) for e in cat.values()
            if _in_scope(e, carrier, product, state, doc_type, product_name) and _allowed(e, use)]


def _words(values) -> str:
    """Values as plain words for a sentence ("monthly eft", not monthly_eft)."""
    return ", ".join(str(v).replace("_", " ") for v in values) or "nothing"


def _name(e: Dict[str, object]) -> str:
    return "%s%s" % (e.get("title") or e.get("doc_type"), (" v" + str(e.get("version"))) if e.get("version") else "")


def lookup_fact(data_dir, carrier: str, key: str, product: str = "", state: str = "",
                today: Optional[date] = None, review_days: int = REVIEW_DAYS, use: str = "",
                product_name: str = "") -> Dict[str, object]:
    """What the cited, current carrier material says about one fact. Never a guess.

    result:
      found                one answer from current material. `citations` {doc_id: where}, `citable` (every
                           source gives a page or section for it; a fact that can't be cited never flags or
                           requires anything), `required` (the material marks it required).
      conflict             current documents disagree (or, with no product given, material for different
                           products disagrees): a question for a person.
      unverified_conflict  the current answer, and another version on file that isn't replaced (not reviewed
                           yet, or stale) saying something else: a question, never a confident answer.
      unverified           only stale, unreviewed, expired or replaced material says anything.
      missing              nothing on file covers it.
    Every result can carry `upcoming`: a version not in effect yet that says something different ("a new
    version takes effect on <date>"). It never conflicts, flags or requires anything until it's in effect."""
    today = today or date.today()
    k = _norm(key)
    cat = read_catalog(data_dir)
    fr = {d: freshness(e, today, review_days, cat) for d, e in cat.items()}
    scoped = [e for e in cat.values()
              if _in_scope(e, carrier, product, state, "", product_name) and k in (e.get("facts") or {})]
    hits = [e for e in scoped if _allowed(e, use)]
    if scoped and not hits:
        return {"result": "unverified", "key": k, "values": [], "sources": [_cite(e, today, review_days, cat)
                                                                           for e in scoped],
                "say": "There's %s material on file about %s, but it's marked for %s only, not for %s, so it "
                       "can't confirm this." % (carrier, k.replace("_", " "), " and ".join(sorted({
                           u.replace("_", " ") for e in scoped for u in (e.get("permitted_use") or ["reference"])})),
                           _norm(use).replace("_", " "))}
    upcoming_e = [e for e in hits if fr[e["doc_id"]] == "not_yet_effective"]
    hits = [e for e in hits if fr[e["doc_id"]] != "not_yet_effective"]
    usable = [e for e in hits if fr[e["doc_id"]] == "current"]

    def cite(e):
        return _cite(e, today, review_days, cat)

    def finish(res):
        cur = res.get("values") if res.get("result") == "found" else None
        ups = [e for e in upcoming_e if cur is None or list(e["facts"][k]) != list(cur)]
        if ups:
            res["upcoming"] = [{"doc_id": e["doc_id"], "effective_date": e.get("effective_date") or "",
                                "values": list(e["facts"][k]), "title": _name(e)} for e in ups]
            res["say"] = res["say"] + " " + " ".join(
                "A new version (%s) takes effect on %s and says %s." % (_name(e), e.get("effective_date"),
                                                                       _words(e["facts"][k])) for e in ups)
        return res

    if not hits:
        return finish({"result": "missing", "key": k, "values": [], "sources": [],
                       "say": "Your carrier material on file doesn't cover %s for %s. Check the carrier's current "
                              "guide; I won't fill it in from memory." % (k.replace("_", " "), carrier)})
    if not usable:
        return finish({"result": "unverified", "key": k, "values": [], "sources": [cite(e) for e in hits],
                       "say": "The only material on file about %s for %s is %s, so it can't confirm this. A "
                              "current, reviewed version is needed." % (
                                  k.replace("_", " "), carrier,
                                  ", ".join(sorted({LABELS[fr[e["doc_id"]]] for e in hits})))})
    answers: Dict[tuple, list] = {}
    for e in usable:
        answers.setdefault(tuple(e["facts"][k]), []).append(e)
    cites = [cite(e) for e in usable]
    if len(answers) > 1:
        if not product and len({str(e.get("product") or "") for e in usable}) > 1:
            by = ["%s says %s" % (("for " + e["product"].replace("_", " ")) if e.get("product") else
                                  "for every product", _words(e["facts"][k])) for e in usable]
            return finish({"result": "conflict", "key": k, "values": [list(v) for v in answers], "sources": cites,
                           "say": "Your %s material differs by product about %s: %s. Which product is this for?"
                                  % (carrier, k.replace("_", " "), "; ".join(by))})
        parts = ["%s says %s" % (_name(e), _words(e["facts"][k])) for e in usable]
        return finish({"result": "conflict", "key": k, "values": [list(v) for v in answers], "sources": cites,
                       "say": "Your current %s material disagrees about %s: %s. Which one is right is a question "
                              "for you or the carrier; I won't pick one." % (carrier, k.replace("_", " "),
                                                                              "; ".join(parts))})
    value = list(next(iter(answers)))
    # Another version on file that isn't replaced (not reviewed yet, stale, expired) and says something
    # different is a question, never silently dropped: only a replaced or withdrawn one is ignored.
    others = [e for e in hits if fr[e["doc_id"]] not in ("current", "superseded", "withdrawn")
              and list(e["facts"][k]) != value]
    if others:
        parts = ["%s (%s) says %s" % (_name(e), LABELS.get(fr[e["doc_id"]]), _words(e["facts"][k])) for e in others]
        return finish({"result": "unverified_conflict", "key": k, "values": value,
                       "other_values": [list(e["facts"][k]) for e in others],
                       "sources": cites + [cite(e) for e in others],
                       "say": "The current reviewed %s material says %s for %s, but %s. Which one stands is a "
                              "question for you or the carrier (review the newer one, or mark the old one "
                              "replaced); I won't pick one." % (carrier, _words(value), k.replace("_", " "),
                                                                 "; ".join(parts))})
    scope_words = ""
    if not product:
        prods = sorted({str(e.get("product") or "") for e in usable if e.get("product")})
        if prods:
            scope_words += " for %s" % " and ".join(p.replace("_", " ") for p in prods)
    if not state:
        sts = sorted({st for e in usable for st in (e.get("states") or [])})
        if sts and all(e.get("states") for e in usable):
            scope_words += " in %s" % ", ".join(sts)
    citations = {e["doc_id"]: ((e.get("fact_meta") or {}).get(k) or {}).get("where", "") for e in usable}
    required = any(((e.get("fact_meta") or {}).get(k) or {}).get("required") for e in usable)
    return finish({"result": "found", "key": k, "values": value, "sources": cites, "scope_note": scope_words.strip(),
                   "citations": citations, "citable": all(citations.values()), "required": required,
                   "say": "%s (from %s%s%s)." % (
                       _words(value) if value else ("required" if required else "nothing"),
                       "; ".join(_name(e) + ((", " + citations[e["doc_id"]]) if citations[e["doc_id"]] else "")
                                 for e in usable),
                       (", written" + scope_words) if scope_words else "",
                       "" if all(citations.values()) else "; no page given, so it can't be cited")})


def check_value(data_dir, carrier: str, key: str, value: str, product: str = "", state: str = "",
                today: Optional[date] = None, review_days: int = REVIEW_DAYS, use: str = "",
                product_name: str = "") -> Dict[str, object]:
    """Is this value allowed by the current cited material?

    supported, unsupported, needs_detail (the value is only part of a listed one: "monthly" against
    "monthly_eft"; never folded, the caller settles the detail, like the payment method), or the lookup's
    conflict / unverified_conflict / unverified / missing passed straight through (supported None)."""
    res = lookup_fact(data_dir, carrier, key, product, state, today, review_days, use, product_name)
    v = _norm(value)
    if res["result"] == "unverified_conflict" and v in res["values"] and all(v in o for o in res["other_values"]):
        return dict(res, result="supported", value=v, supported=True,
                    say="%s: every version on file allows it, including the one not reviewed yet. %s" % (
                        v.replace("_", " ").capitalize(), res["say"]))
    if res["result"] != "found":
        return dict(res, value=v, supported=None)
    if v in res["values"]:
        return dict(res, result="supported", value=v, supported=True)
    near = [x for x in res["values"] if x.startswith(v + "_")]
    if near:
        return dict(res, result="needs_detail", value=v, supported=None, candidates=near,
                    say="The material lists %s, not plain %s. Which one is it (for example, is it paid by bank "
                        "draft)? %s" % (_words(near), v.replace("_", " "), res["say"]))
    return dict(res, result="unsupported", value=v, supported=False,
                say="%s isn't one of the %s the current %s material lists (%s). %s" % (
                    v.replace("_", " "), res["key"].replace("_", " "), carrier, _words(res["values"]), res["say"]))


def version_conflicts(data_dir, today: Optional[date] = None, review_days: int = REVIEW_DAYS) -> List[Dict[str, object]]:
    """Pairs of active documents with the same carrier, product, type and overlapping states but different
    versions, neither replaced: a person decides which one stands."""
    today = today or date.today()
    cat = read_catalog(data_dir)
    active = [e for e in cat.values()
              if freshness(e, today, review_days, cat) not in ("superseded", "withdrawn", "not_yet_effective")]
    out = []
    for i, a in enumerate(active):
        for b in active[i + 1:]:
            if _norm(a["carrier"]) != _norm(b["carrier"]) or a.get("doc_type") != b.get("doc_type"):
                continue
            if (a.get("product") or "") != (b.get("product") or ""):
                continue
            na, nb = _norm(a.get("product_name")), _norm(b.get("product_name"))
            if na and nb and na != nb:
                continue
            sa, sb = set(a.get("states") or []), set(b.get("states") or [])
            if sa and sb and not (sa & sb):
                continue
            if (a.get("version") or "") == (b.get("version") or "") and a.get("sha256") == b.get("sha256"):
                continue
            out.append({"carrier": a["carrier"], "doc_type": a["doc_type"], "product": a.get("product") or "",
                        "docs": [_cite(a, today, review_days, cat), _cite(b, today, review_days, cat)]})
    return out
