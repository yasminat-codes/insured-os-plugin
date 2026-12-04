"""Follow-up sequences (follow-up skill): which days each step of a sequence falls on.

The default timings come from docs/03-modules.md, module 4, and are suggestions the agent can change:
  new_lead  first touch the same day, then about two weeks of light follow-up: days 0, 1, 3, 7 and 14
  no_show   the same day, the next day and three days later: days 0, 1 and 3
  quote     two, five and ten days after the quote went out
  nurture   a gentle check-in at two weeks, one month and two months

Steps are counted from the day of the real event that started the sequence (the inquiry, the missed
meeting, the day the quote went out), never from the day someone asks again. The agent's own timings, when
they set them, live in their data folder at skill-state/follow-up/sequences.json, for example
{"quote": [3, 7, 14]}. A timing there that can't be used is ignored and named, so the defaults still work.

Standard library only. Nothing here reads or writes a person's records.
"""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_SEQUENCES: Dict[str, List[int]] = {
    "new_lead": [0, 1, 3, 7, 14],
    "no_show": [0, 1, 3],
    "quote": [2, 5, 10],
    "nurture": [14, 30, 60],
}

KIND_ALIASES = {
    "new-lead": "new_lead", "newlead": "new_lead", "lead": "new_lead", "speed_to_lead": "new_lead",
    "no-show": "no_show", "noshow": "no_show", "missed": "no_show",
    "quote_sent": "quote", "quote-sent": "quote",
    "nurture_sequence": "nurture",
}

KIND_WORDS = {
    "new_lead": "new lead",
    "no_show": "no-show",
    "quote": "quote follow-up",
    "nurture": "nurture",
}

# What each kind is for, the way the compliance check names purposes.
KIND_PURPOSE = {"new_lead": "sales", "no_show": "sales", "quote": "quote", "nurture": "marketing"}

MAX_STEPS = 10
MAX_OFFSET = 365
OVERRIDES_FILE = Path("skill-state") / "follow-up" / "sequences.json"


def normalize_kind(kind) -> str:
    k = str(kind or "").strip().lower().replace(" ", "_")
    k = KIND_ALIASES.get(k, k)
    if k not in DEFAULT_SEQUENCES:
        raise ValueError("I don't know a %r sequence. Use one of: %s."
                         % (kind, ", ".join(sorted(DEFAULT_SEQUENCES))))
    return k


def _valid_offsets(value) -> bool:
    if not isinstance(value, list) or not value or len(value) > MAX_STEPS:
        return False
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_OFFSET for v in value):
        return False
    return all(a < b for a, b in zip(value, value[1:]))


def load_overrides(data_dir) -> Tuple[Dict[str, List[int]], List[str]]:
    """The agent's own timings ({kind: offsets}) and plain notes about any that couldn't be used."""
    if not data_dir:
        return {}, []
    p = Path(data_dir) / OVERRIDES_FILE
    if not p.is_file():
        return {}, []
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError):
        return {}, ["Your own follow-up timings (skill-state/follow-up/sequences.json) can't be read, so the "
                    "usual timings are used."]
    out: Dict[str, List[int]] = {}
    notes: List[str] = []
    if not isinstance(raw, dict):
        return {}, ["Your own follow-up timings aren't in the right shape, so the usual timings are used."]
    for key, value in raw.items():
        try:
            kind = normalize_kind(key)
        except ValueError:
            notes.append("A timing for %r was skipped: there's no sequence by that name." % key)
            continue
        if _valid_offsets(value):
            out[kind] = list(value)
        else:
            notes.append("Your %s timing was skipped: it needs whole days from 0 to %d, in order, %d steps at "
                         "most." % (KIND_WORDS[kind], MAX_OFFSET, MAX_STEPS))
    return out, notes


def offsets_for(kind, data_dir=None) -> Tuple[List[int], str, List[str]]:
    """(offsets, where they came from: "default" or "yours", notes)."""
    k = normalize_kind(kind)
    overrides, notes = load_overrides(data_dir)
    if k in overrides:
        return overrides[k], "yours", notes
    return list(DEFAULT_SEQUENCES[k]), "default", notes


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("I can't read the date %r. Use a date like 2026-11-16." % value)


def sequence_dates(kind, start, data_dir=None, offsets: Optional[List[int]] = None) -> List[date]:
    """The day each step falls on, counted from the real event that started the sequence."""
    day0 = _as_date(start)
    if offsets is None:
        offsets, _src, _notes = offsets_for(kind, data_dir)
    elif not _valid_offsets(list(offsets)):
        raise ValueError("Offsets need whole days from 0 to %d, in order." % MAX_OFFSET)
    return [day0 + timedelta(days=int(n)) for n in offsets]


def step_label(kind, number: int, total: int) -> str:
    """Plain words for one step: "Quote follow-up, 2 of 3"."""
    k = normalize_kind(kind)
    word = KIND_WORDS[k]
    if k == "new_lead" and number == 1:
        return "First touch to a new lead"
    return "%s%s, %d of %d" % (word[0].upper(), word[1:], number, total)
