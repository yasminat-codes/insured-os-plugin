"""Log a touch the agent made by hand: a call, text, voicemail, email or WhatsApp from their own phone or email.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_touch.py --data-dir "<folder>" --person-id PA-L-001 --channel call
    scripts/run scripts/cli/ios_touch.py --phone 267-555-0177 --channel text --when 2026-11-16T14:05 \
        --note "Sent the quote summary she asked for"
    scripts/run scripts/cli/ios_touch.py --email lena.park@example.com --channel email --purpose service
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
Add --dry-run to see the line without writing it. JSON is always printed.

Why: the compliance check counts calls and texts from logs/touch-log.csv (for
example the 3 sales calls in 24 hours cap in some states). A send through a
connector is logged by the post-send hook; a touch the agent made themselves
is logged with this tool, so it counts too. Never edit the log by hand.

Who: --person-id, --phone, --email or --name (at least one). Someone in the
records is logged under their person id, so every key they're known by
counts. Someone not in the records yet is logged under the phone (calls,
texts, voicemails, WhatsApp) or the email (email), with a warning.

--channel: call, text (or sms), voicemail, email or whatsapp. A meeting
  (in person, Zoom, a home visit) isn't a touch: it's refused, and goes in
  the person's notes instead (household.md, or the lead's notes cell).
--purpose: sales (the default when blank), marketing, quote, recruiting,
  service, reminder or education. Blank counts as sales, so a touch can
  never skip the call cap by accident.
--when: when it happened (2026-11-16T14:05, or with a zone like
  2026-11-16T14:05-05:00); default now. A time with no zone is read in the
  agent's time_zone from agent/profile.md, else this computer's. A date
  alone isn't enough (a guess could put it in the wrong 24 hours), and a
  time in the future is refused.
--direction: out (default; the agent reached out) or in (they called or
  wrote back).
--checked: pass or fixed, when the words were a draft that passed the
  compliance check before the agent sent it; warn when the check left a
  warning the agent read and okayed (approved with --ack-warnings, added
  2026-11-22 for recruiting messages). Blank otherwise.
--template-id: the approved template's id, when one was used.
--note: one line worth keeping ("left a voicemail about the quote"). It's
  added as a dated line to the person's notes: clients/<household>/touches.md
  for a household member, the notes cell in leads/open-leads.csv for a lead.
  Never health details, policy numbers or other private details; a note that
  looks like it holds a Social Security number is refused.
--now: the time to treat as now (2026-11-16T09:10:00-05:00), for tests.

The line goes in logs/touch-log.csv in the post-send hook's format
(timestamp in UTC with a Z, person_id, channel, direction, purpose,
template_id, approved_by "agent", compliance_check), through
records.append_csv, under the folder's lock, so two tools never write at
once. When the log is open in another program (Excel), the line waits in
logs/touch-log.pending.csv, which every check reads too. A touch already in
the log (same person, channel, direction and purpose, in the same minute) is
refused, so nothing is counted twice; an inbound callback next to an outbound
call, or a service call next to a sales call, is a different touch. --again
logs a real second one in the same minute (a dropped call redialed).

JSON: {"ok", "logged", "dry_run", "duplicate", "data_dir", "person": {"person_id", "name", "record"},
       "row": {...}, "written_to", "note_saved_to", "warnings": [...], "message"}

Exit codes: 0 logged (or would be, with --dry-run), 1 something to fix (no
folder, person not found, already logged, a file can't be read or saved),
2 bad arguments (a meeting, an unknown channel or purpose, a time that
can't be read or is in the future).
"""

import argparse
import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths, records  # noqa: E402

TOUCH_HEADER = ["timestamp", "person_id", "channel", "direction", "purpose", "template_id", "approved_by",
                "compliance_check"]

CHANNELS = {
    "call": "call", "phone": "call", "phone_call": "call", "phone-call": "call", "dial": "call",
    "text": "sms", "sms": "sms", "mms": "sms", "texts": "sms",
    "voicemail": "voicemail", "vm": "voicemail",
    "email": "email", "e-mail": "email", "mail": "email",
    "whatsapp": "whatsapp", "wa": "whatsapp",
}
MEETINGS = {"meeting", "meet", "in-person", "in_person", "inperson", "zoom", "video", "visit", "home-visit",
            "home_visit", "appointment", "appt", "seminar", "lunch", "coffee", "teams", "google-meet"}
PHONE_CHANNELS = {"call", "sms", "voicemail", "whatsapp"}
PURPOSES = ("sales", "marketing", "quote", "recruiting", "service", "reminder", "education")
CHANNEL_WORDS = {"call": "call", "sms": "text", "voicemail": "voicemail", "email": "email",
                 "whatsapp": "WhatsApp message"}
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")


def _load_optout():
    """The opt-out tool's folder and person lookup, shared so every tool finds people the same way."""
    spec = importlib.util.spec_from_file_location("_ios_optout_for_touch",
                                                  str(Path(__file__).with_name("ios_optout.py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_optout = _load_optout()
BadArgs, Problem = _optout.BadArgs, _optout.Problem


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _channel(raw: str) -> str:
    word = (raw or "").strip().lower().replace(" ", "-")
    if word in MEETINGS or word.replace("-", "_") in MEETINGS:
        raise BadArgs("A meeting isn't a touch for the log. Add it to the person's notes instead: a dated line "
                      "in their household.md (clients) or the notes cell of their lead row, with the CRM "
                      "adapter's add_note.")
    if word not in CHANNELS:
        raise BadArgs("--channel can be call, text, voicemail, email or whatsapp, not %r." % raw)
    return CHANNELS[word]


def _purpose(raw) -> str:
    word = (raw or "").strip().lower()
    if not word:
        return "sales"
    if word not in PURPOSES:
        raise BadArgs("--purpose can be %s (or blank, which counts as sales), not %r." % (", ".join(PURPOSES), raw))
    return word


def _now(args, zone) -> datetime:
    try:
        now = records.parse_now(args.now, zone)
    except ValueError as exc:
        raise BadArgs(str(exc))
    return now or datetime.now(timezone.utc)


def _when(raw, zone, now: datetime) -> datetime:
    if raw is None or str(raw).strip() == "":
        return now
    text = str(raw).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        raise BadArgs("--when needs a time as well as the date (2026-11-16T14:05), so the touch counts in the "
                      "right 24 hours. Ask the agent roughly when it was.")
    when = records.to_instant(text, zone)
    if when is None:
        raise BadArgs("I can't read the time %r. Use a time like 2026-11-16T14:05." % raw)
    if when > now + timedelta(minutes=5):
        raise BadArgs("--when %s is in the future. Log a touch once it has happened." % raw)
    return when


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _who(data_dir, args, channel, warnings):
    """(person dict or None, the key for the log line)."""
    person, ident = _optout._resolve_person(data_dir, args, warnings)
    if person is not None and str(person.get("person_id") or "").strip():
        return person, str(person["person_id"]).strip()
    phone, email = ident.get("phone") or "", ident.get("email") or ""
    if channel in PHONE_CHANNELS:
        if not phone:
            raise Problem("I couldn't find them in your records, and a %s needs their phone number to be counted. "
                          "Give it with --phone." % CHANNEL_WORDS[channel])
        key = phone
    else:
        if not email:
            raise Problem("I couldn't find them in your records, and an email needs their email address to be "
                          "counted. Give it with --email.")
        key = email
    warnings.append("They aren't in your records yet, so I logged it against %s. Add them as a lead when you "
                    "can." % key)
    return None, key


def _duplicate(data_dir, person, key, channel, when: datetime, direction: str = "out", purpose: str = "sales") -> bool:
    """Already logged: the same person, channel, direction and purpose in the same minute. A line with no
    direction is an outgoing one, and one with no purpose a sales one (how the check counts them)."""
    start = when.astimezone(timezone.utc).replace(second=0, microsecond=0)
    found = records.touches_for(data_dir, person=person if person is not None else None,
                                keys=None if person is not None else [key],
                                since=start - timedelta(microseconds=1), until=start + timedelta(seconds=59.999999),
                                channels=[channel], direction=None)
    for _ts, row in found:
        d = (row.get("direction") or "").strip().lower() or "out"
        p = (row.get("purpose") or "").strip().lower() or "sales"
        if d == direction and p == purpose:
            return True
    return False


def _local_date(when: datetime, zone) -> str:
    tz = records._zone(zone) if zone else None
    try:
        return (when.astimezone(tz) if tz is not None else when.astimezone()).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return when.strftime("%Y-%m-%d")


def _save_note(data_dir, person, line: str):
    """Add the dated note line to the person's notes. Returns the file it went to, or ''."""
    if person is None:
        return ""
    data_dir = Path(data_dir)
    if person.get("source") == "household" and person.get("household_slug"):
        path = data_dir / "clients" / str(person["household_slug"]) / "touches.md"
        with paths.file_lock(path):
            text = path.read_text(encoding="utf-8") if path.is_file() else "# Touches\n\n"
            if text and not text.endswith("\n"):
                text += "\n"
            paths.write_text_safely(path, text + "- " + line + "\n")
        return str(path.relative_to(data_dir)).replace("\\", "/")
    if person.get("source") == "lead":
        path = data_dir / "leads" / "open-leads.csv"
        pid = str(person.get("person_id") or "")

        def change(row):
            if (row.get("lead_id") or "").strip() != pid or "notes" not in row:
                return False
            old = (row.get("notes") or "").strip()
            row["notes"] = (old + "; " if old else "") + line
            return True

        if records._rewrite_csv(path, change):
            return "leads/open-leads.csv"
    return ""


def run(args, out):
    channel = _channel(args.channel)
    purpose = _purpose(args.purpose)
    direction = (args.direction or "out").strip().lower()
    if args.note and SSN_RE.search(args.note):
        raise BadArgs("The note looks like it holds a Social Security number. Leave private details out of notes.")
    data_dir = _optout._find_folder(args.data_dir)
    out["data_dir"] = str(data_dir)
    zone = records.agent_zone_name(data_dir)
    now = _now(args, zone)
    when = _when(args.when, zone, now)
    warnings = []
    person, key = _who(data_dir, args, channel, warnings)
    row = {
        "timestamp": _stamp(when),
        "person_id": key,
        "channel": channel,
        "direction": direction,
        "purpose": purpose,
        "template_id": (args.template_id or "").strip(),
        "approved_by": "agent",
        "compliance_check": (args.checked or "").strip().lower(),
    }
    log = Path(data_dir) / "logs" / "touch-log.csv"
    name = _optout._display_name(person) if person else ""
    who = _optout._who_words(person, key) if person else key
    out.update({"person": {"person_id": key if person else "", "name": name,
                           "record": (person or {}).get("source") or None},
                "row": row, "warnings": warnings})
    word = CHANNEL_WORDS[channel]
    when_words = row["timestamp"].replace("T", " ").replace("Z", " UTC")
    with paths.file_lock(log):
        if not args.again and _duplicate(data_dir, person, key, channel, when, direction, purpose):
            out.update({"ok": False, "logged": False, "duplicate": True,
                        "message": "That %s %s %s at %s (%s) is already in the touch log, so I didn't add it "
                                   "again. If it really was a second one in the same minute (a dropped call "
                                   "redialed, say), run it again with --again."
                                   % (word, "to" if direction == "out" else "from", who, when_words, purpose)})
            return 1
        if args.dry_run:
            out.update({"ok": True, "logged": False, "duplicate": False,
                        "message": "Would log a %s %s %s at %s (%s)." % (
                            word, "to" if direction == "out" else "from", who, when_words, purpose)})
            return 0
        written = records.append_csv(log, row, header=TOUCH_HEADER)
    rel = "logs/" + Path(str(written)).name
    lines = ["Logged a %s %s %s at %s (%s) in %s." % (word, "to" if direction == "out" else "from", who,
                                                      when_words, purpose, rel)]
    if rel.endswith(".pending.csv"):
        lines.append("The touch log is open in another program, so the line waits in %s and still counts. "
                     "Close logs/touch-log.csv when you can." % rel)
    note_to = ""
    if args.note:
        note_line = "%s %s (%s): %s" % (_local_date(when, zone), word, purpose, " ".join(args.note.split()))
        try:
            note_to = _save_note(data_dir, person, note_line)
        except (OSError, TimeoutError, records.UnreadableFileError) as exc:
            warnings.append("The touch is logged, but I couldn't add the note (%s). Try again once the file "
                            "is closed." % exc.__class__.__name__)
        if note_to:
            lines.append("Added the note to %s." % note_to)
        elif person is None:
            warnings.append("They aren't in your records, so the note wasn't saved anywhere.")
    out.update({"ok": True, "logged": True, "duplicate": False, "written_to": rel, "note_saved_to": note_to,
                "message": " ".join(lines + warnings)})
    return 0


def main(argv=None) -> int:
    parser = _Parser(description="Log a call, text, voicemail, email or WhatsApp the agent made by hand.")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--person-id", help="their person or lead id")
    parser.add_argument("--phone", help="their phone number")
    parser.add_argument("--email", help="their email address")
    parser.add_argument("--name", help="their full name (must match exactly one person in your records)")
    parser.add_argument("--channel", required=True, help="call, text, voicemail, email or whatsapp")
    parser.add_argument("--purpose", default="", help="sales (default), marketing, quote, recruiting, service, "
                                                      "reminder or education")
    parser.add_argument("--when", help="when it happened (2026-11-16T14:05); default now")
    parser.add_argument("--direction", choices=["out", "in"], default="out", help="out (default) or in")
    parser.add_argument("--checked", choices=["pass", "fixed", "warn"],
                        help="the draft passed the compliance check first (warn: a warning the agent read and "
                             "okayed, approved with --ack-warnings)")
    parser.add_argument("--template-id", help="the approved template used, if any")
    parser.add_argument("--note", help="one line worth keeping, added to the person's notes")
    parser.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
    parser.add_argument("--again", action="store_true",
                        help="log it even though the same touch is already in the log for that minute "
                             "(a real second one, like a dropped call redialed)")
    parser.add_argument("--dry-run", action="store_true", help="show the line, write nothing")
    parser.add_argument("--json", action="store_true", help="print JSON (always on)")
    args = parser.parse_args(argv)

    out = {"ok": False, "logged": False, "dry_run": bool(args.dry_run), "duplicate": False}
    try:
        if not any((args.person_id, args.phone, args.email, args.name)):
            raise BadArgs("Say who: --person-id, --phone, --email or --name.")
        code = run(args, out)
    except BadArgs as exc:
        out.update({"ok": False, "error": str(exc), "message": str(exc)})
        print(json.dumps(out, indent=2, ensure_ascii=False))
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except Problem as exc:
        out.update({"ok": False, "error": str(exc), "message": str(exc)})
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 1
    except records.UnreadableFileError as exc:
        msg = "%s %s" % (exc.reason, exc.fix)
        out.update({"ok": False, "error": msg, "message": "Nothing was logged. " + msg})
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 1
    except (OSError, TimeoutError) as exc:
        msg = ("I couldn't save it (%s), so nothing was logged. Check the folder isn't read-only and the file "
               "isn't open in another program, then try again." % exc.__class__.__name__)
        out.update({"ok": False, "error": msg, "message": msg})
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
