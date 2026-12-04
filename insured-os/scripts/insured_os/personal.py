"""Personal contacts: addresses the agent marked as personal (family, friends, vendors), not clients.

A message to someone who isn't in the Insured OS records and is on this list goes out without a
compliance pass, because the agent said it's personal. Stops still count: the send hook checks the
opt-out list for every address first. Someone in the records is never treated as personal, even
when they're on this list.

The list lives in the agent's folder at rules/personal-contacts.csv (address, added_at, note).
Phones are kept as their last 10 digits and emails lowercased, the same keys the send hook uses.
"""

import csv
import os
from pathlib import Path
from typing import List, Optional

from . import identity, records

FILE = Path("rules") / "personal-contacts.csv"
HEADER = ["address", "added_at", "note"]


def key_for(value: str) -> str:
    """The list key for a phone or email, or "" when it's neither."""
    text = str(value or "").strip()
    if "@" in text:
        return identity.email_key(text)
    return identity.phone_key(text)


def load(data_dir) -> List[str]:
    """Every address on the list. A list that can't be read raises: it never counts as empty."""
    path = Path(data_dir) / FILE
    if not path.exists():
        return []
    return [row["address"] for row in records.read_csv(path, required=["address"]) if row.get("address")]


def is_personal(data_dir, key: str) -> bool:
    return bool(key) and key in load(data_dir)


def add(data_dir, value: str, note: str = "") -> Optional[str]:
    """Put an address on the list. Returns the key, or None when value isn't a phone or email."""
    key = key_for(value)
    if not key:
        return None
    if key not in load(data_dir):
        records.append_csv(Path(data_dir) / FILE, {"address": key, "added_at": records.utc_stamp(), "note": note},
                           header=HEADER)
    return key


def remove(data_dir, value: str) -> bool:
    """Take an address off the list. True when it was there."""
    key = key_for(value)
    path = Path(data_dir) / FILE
    if not key or not path.exists():
        return False
    rows = records.read_csv(path, required=["address"])
    keep = [r for r in rows if r.get("address") != key]
    if len(keep) == len(rows):
        return False
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADER, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(keep)
    os.replace(tmp, path)
    return True
