"""Show what Insured OS checked, sent or changed by reading its local logs."""

import argparse
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from insured_os import context, identity, operations, paths, records
from insured_os.compliance import levels


CHANNELS = {"sms": "text", "email": "email", "call": "call", "whatsapp": "WhatsApp message",
            "voicemail": "voicemail", "post": "post", "page": "page", "ad": "ad", "application": "application"}


def _names(root):
    names = {}
    for person in identity.people(root):
        parts = person.name.split()
        if not parts:
            continue
        first = parts[0]
        last = f" {parts[-1][0]}." if len(parts) > 1 and parts[-1][0].isalpha() else ""
        label = first + last
        if not first.replace("-", "").replace("'", "").isalpha() or context._private_reason(label, []):
            continue
        for key in person.ids + person.phones + person.emails:
            key = key.lower()
            names[key] = label if names.get(key, label) == label else "Contact"
    return names


def _json_rows(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def _stamp(row):
    value = row.get("timestamp") or row.get("ts") or row.get("time")
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _channel(row):
    return CHANNELS.get(row.get("channel", row.get("item_type")), "message")


def _checked(row):
    words = {"pass": "passed", "fixed": "rewrite offered", "warn": "warning", "blocked": "held"}
    result = words.get(row.get("result"), "checked")
    codes = re.findall(r"[A-Z][A-Z0-9_]{3,}", str(row.get("reason") or ""))
    groups = [levels.GROUPS[group]["name"].lower() for group in dict.fromkeys(map(levels.group_of, codes)) if group]
    return f"{_channel(row).capitalize()} checked, {result}" + (f" about {', '.join(groups)}" if groups else "")


def _record(row):
    return "Record updated" if row.get("phase") in ("local_written", "crm_confirmed", "reconciled") else ""


def _settings(row):
    group = levels.GROUPS.get(row.get("group"), {}).get("name") or "Check settings"
    level = row.get("new_level")
    return f"{group} set to {level}" if level in levels.LEVELS else "Check settings changed"


def activity(root, since, now, zone):
    problems = []
    try:
        names = _names(root)
    except (OSError, ValueError, records.UnreadableFileError):
        names = {}
        problems.append("I couldn't read the names on file.")
    logs = root / "logs"
    sources = (
        ("Messages checked", "the check log", lambda: records.read_csv(logs / "compliance-log.csv"),
         lambda row: _checked(row) if row.get("checks_run") not in ("touch", "post_send", "send_hook;recheck") else ""),
        ("Messages sent", "the contact log", lambda: records.read_csv(logs / "touch-log.csv"),
         lambda row: f"{_channel(row).capitalize()} sent" if row.get("direction") == "out" else ""),
        ("Records changed", "the record changes log", lambda: operations.read_journal(root), _record),
        ("Stops recorded", "the stop list", lambda: records.read_csv(logs / "opt-outs.csv"),
         lambda row: "Stop recorded " + (f"for {_channel(row)}" if row.get("channel") != "all" else "for every channel")),
        ("Settings changed", "the rule changes log", lambda: _json_rows(logs / "rule-changes.jsonl"), _settings),
    )
    output = []
    for heading, label, read, describe in sources:
        events = set()
        try:
            for row in read():
                if not isinstance(row, dict):
                    continue
                stamp = _stamp(row)
                if stamp is None or stamp > now or stamp.astimezone(zone).date() < since:
                    continue
                target = str(row.get("person_id") or row.get("item_ref") or row.get("target") or "").lower()
                person = names.get(target, "Contact") if target else ""
                desc = describe(row)
                if desc:
                    events.add((stamp.astimezone(zone), person, desc))
        except (OSError, ValueError, records.UnreadableFileError):
            problems.append(f"I couldn't read {label}.")
        if events:
            output.append(heading)
            for stamp, person, desc in sorted(events):
                moment = stamp.strftime("%I:%M %p").lstrip("0").lower()
                if stamp.date() != now.astimezone(zone).date():
                    moment = stamp.strftime("%m/%d ") + moment
                output.append("  ".join(item for item in (moment, person, desc) if item))
    return output + problems or ["No activity in this date range."]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("today",))
    ap.add_argument("--data-dir")
    ap.add_argument("--since", help="start date, YYYY-MM-DD")
    ap.add_argument("--now", help="ISO date and time, for tests")
    args = ap.parse_args()
    root = Path(args.data_dir).expanduser() if args.data_dir else paths.find_data_folder()
    if root is None or not paths.looks_like_data_folder(root):
        ap.error("I can't find your Insured OS records.")
    zone = records._zone(str(records.read_agent_profile(root).get("time_zone") or ""))
    now = records.parse_now(args.now, zone) if args.now else datetime.now(timezone.utc)
    if now is None:
        ap.error("Give the current time in ISO form.")
    try:
        since = date.fromisoformat(args.since) if args.since else now.astimezone(zone).date()
    except ValueError:
        ap.error("Use YYYY-MM-DD for the start date.")
    print("\n".join(activity(root, since, now, zone)))


if __name__ == "__main__":
    main()
