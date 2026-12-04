"""Record new consent for one channel, or set someone's Do Not Call status.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_consent.py --person-id PA-002 --grant email \
        --source "inbound email asking for her review" --date 2026-11-16T09:05
    scripts/run scripts/cli/ios_consent.py --name "Dana Cole" --grant sms --source "web form" \
        --wording-ref CW-2026-01
    scripts/run scripts/cli/ios_consent.py --person-id PA-L-200 --dnc internal
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
Add --json for machine output and --dry-run to see what would be written.

Who: --person-id, --phone, --email or --name (at least one). The person must
be in the records (a lead row or a household file). If the details given
belong to different people, nothing is written.

--grant CHANNEL (sms, call, email or whatsapp): they said yes to this one
  channel ("New consent after a stop"). Needs --source, in plain words
  ("inbound email asking for her review", "said yes on a call 11/16",
  "texted START"). Writes:
    logs/consent-log.csv  one "granted" line, in UTC with a Z
    their record          that channel's consent set to yes with its date
                          and source (a lead row's consent_wording_ref is
                          blanked when this yes has no wording)
  --date: when they said yes (2026-11-16 or 2026-11-16T09:05); default now.
    A date alone counts as the START of that day, so it never outranks a
    stop said later that day. Never later than now.
  --wording-ref: only when they agreed through that exact written wording
    and it's on rules/consent-wording.md. A spoken yes, an email asking for
    something or a START text gets none. A reference that isn't on the list
    is refused, and so is one whose row is dated after this yes or names
    other places it's used ("Used on"): that can't be the wording they saw.
  A yes dated at or before a stop on that channel that still stands isn't
  written (it couldn't reopen anything): give the real time with --date.
  One channel reopens only: every other stop stays as it was. The reply says
  "open again" only when a stop had reached that channel and this yes
  reopened it; otherwise "yes, recorded". A yes with no wording is good for
  messages the agent sends by hand, never for automated ones, and the reply
  says so. With dnc_status internal, calls and texts stay blocked and the
  reply says that instead.
  On a lead row, texts and calls share one set of proof columns: when the
  other channel already has a yes with other proof, those columns stay with
  it, and this yes's proof is the log line (what the check reads).

--dnc VALUE (internal, national, state, both or clear): set dnc_status on
  their own lead row or person block, to exactly this value. internal means
  they asked not to be called (calls and texts are blocked); national, state
  and both are registry listings; clear means checked and not listed. A
  registry value can go up or down with a fresh check. internal never comes
  off here.

--now ISO: the time to treat as now (2026-11-16T09:10:00-05:00), for the
  record time when --date isn't given and the latest --date can be.

Exit codes: 0 done, 1 something is wrong (no folder, person not found, file
can't be read or saved), 2 bad arguments (including a wording reference
that isn't on the list or doesn't fit this yes, or a yes dated before the stop).
"""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import records  # noqa: E402


def _load_optout():
    """The opt-out tool's folder and person lookup, shared so both tools find people the same way."""
    spec = importlib.util.spec_from_file_location("_ios_optout_shared", str(Path(__file__).with_name("ios_optout.py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_optout = _load_optout()
BadArgs, Problem = _optout.BadArgs, _optout.Problem

CHANNEL_WORDS = {"sms": "texts", "call": "calls", "email": "email", "whatsapp": "WhatsApp"}
# After a yes with no written wording (a spoken yes, a START text): what it does and doesn't cover.
HAND_ONLY = {
    "sms": "You can text them back yourself; automated or marketing texts still need their written okay, "
           "with your consent wording (your consent form gets it).",
    "call": "You can call them yourself; automated calls and voicemail drops still need their written okay, "
            "with your consent wording (your consent form gets it).",
    "whatsapp": "You can message them on WhatsApp yourself; automated or marketing WhatsApp messages still need "
                "their written okay, with your consent wording (your consent form gets it).",
}
DNC_WORDS = {
    "internal": "on your own do-not-call list (they asked not to be called), so calls and texts to them are blocked",
    "national": "on the national Do Not Call registry",
    "state": "on a state Do Not Call list",
    "both": "on the national and a state Do Not Call list",
    "clear": "clear: checked and not on a Do Not Call list",
}


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _person(data_dir, args):
    warnings = []
    person, ident = _optout._resolve_person(data_dir, args, warnings)
    if person is None:
        given = ident.get("person_id") or ident.get("phone") or ident.get("email") or args.name
        raise Problem("I couldn't find %s in your records, so I didn't write anything. Add them as a lead first, "
                      "or check the details." % given)
    return person, warnings


def _record_words(values):
    return " and ".join(("%s to %s" % (k, v)) if v else ("%s to blank" % k) for k, v in values.items())


def run_grant(args, out):
    data_dir = _optout._find_folder(args.data_dir)
    out["data_dir"] = str(data_dir)
    person, warnings = _person(data_dir, args)
    try:
        result = records.record_consent_grant(data_dir, person, args.grant, args.source, when=args.date,
                                              wording_ref=args.wording_ref or "", now=args.now,
                                              dry_run=args.dry_run, phone=args.phone or "")
    except ValueError as exc:
        raise BadArgs(str(exc))
    who = _optout._who_words(person, "")
    ch = result["row"]["channel"]
    word = CHANNEL_WORDS[ch]
    when = result["row"]["timestamp"].replace("T", " ").replace("Z", " UTC")
    lines = ["%s: %s said yes to %s on %s (%s%s)." % (
        "Would record" if args.dry_run else "Recorded", who, word, when, result["row"]["source"],
        (", wording " + result["row"]["wording_ref"]) if result["row"]["wording_ref"] else ", no written wording")]
    if args.dry_run:
        lines.append("Would add 1 \"granted\" line to logs/consent-log.csv.")
    else:
        lines.append("Saved 1 \"granted\" line in %s." % " and ".join(result["written_to"]))
    if result["record_updated"]:
        lines.append("%s %s in %s." % ("Would set" if args.dry_run else "Set", _record_words(result["record_values"]),
                                       result["record_file"]))
    elif person.get("source") == "lead" and ch in ("email", "whatsapp"):
        lines.append("A lead row has no %s consent column, so the log line is the record." % word)
    if result.get("proof_kept_for"):
        lines.append("The lead row's date, source and wording columns stay with their %s yes, so this yes's proof "
                     "is kept in the consent log line, which is what the check reads." % CHANNEL_WORDS[result["proof_kept_for"]])
    if result.get("record_error"):
        lines.append(result["record_error"])
    internal = ch in ("sms", "call") and result.get("dnc_status") == "internal"
    title = word[:1].upper() + word[1:]
    verb = "is" if ch in ("email", "whatsapp") else "are"
    if internal:
        lines.append("Their record still says do not call (internal), so calls and texts stay blocked until the "
                     "agent changes that.")
    elif not result["open"]:
        st = result.get("status") or {}
        by = st.get("by") or {}
        lines.append("%s still stopped for them: %s" % (
            title + " " + verb,
            st.get("note") or "a stop on %s from %s still stands." % (by.get("channel") or "every channel",
                                                                       by.get("time") or "an earlier date")))
    else:
        if result.get("reopened"):
            lines.append("%s %s open again for them. Every other stop stays as it was." % (title, verb))
        else:
            lines.append("%s: yes, recorded." % title)
        if ch != "email" and not result["row"]["wording_ref"]:
            lines.append(HAND_ONLY[ch])
    out.update({"ok": True, "mode": "grant", "recorded": not args.dry_run,
                "person": {"person_id": str(person.get("person_id") or ""), "name": _optout._display_name(person),
                           "record": result["record_file"] or None},
                "channel": ch, "row": result["row"], "written_to": result["written_to"],
                "record_updated": result["record_updated"], "record_values": result["record_values"],
                "record_error": result.get("record_error") or "", "open": bool(result["open"]),
                "reopened": bool(result.get("reopened")), "proof_kept_for": result.get("proof_kept_for") or "",
                "written_consent": bool(result["row"]["wording_ref"]),
                "dnc_status": result.get("dnc_status") or "", "warnings": warnings, "message": " ".join(lines)})
    return lines + warnings


def run_dnc(args, out):
    data_dir = _optout._find_folder(args.data_dir)
    out["data_dir"] = str(data_dir)
    person, warnings = _person(data_dir, args)
    try:
        result = records.set_dnc_value(data_dir, person, args.dnc, dry_run=args.dry_run)
    except ValueError as exc:
        raise Problem(str(exc))
    who = _optout._who_words(person, "")
    if not result["changed"]:
        lines = ["%s's Do Not Call status is already %s in %s. Nothing changed." % (
            who, result["after"], result["record_file"])]
    else:
        lines = ["%s dnc_status for %s from %s to %s in %s." % (
            "Would change" if args.dry_run else "Changed", who, result["before"] or "blank", result["after"],
            result["record_file"])]
    lines.append("They're %s." % DNC_WORDS[result["after"]])
    out.update({"ok": True, "mode": "dnc", "recorded": bool(result["changed"]) and not args.dry_run,
                "person": {"person_id": str(person.get("person_id") or ""), "name": _optout._display_name(person),
                           "record": result["record_file"]},
                "before": result["before"], "after": result["after"], "changed": bool(result["changed"]),
                "warnings": warnings, "message": " ".join(lines)})
    return lines + warnings


def main(argv=None) -> int:
    parser = _Parser(description="Record new consent for one channel, or set someone's Do Not Call status.")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--person-id", help="their person or lead id")
    parser.add_argument("--phone", help="their phone number")
    parser.add_argument("--email", help="their email address")
    parser.add_argument("--name", help="their full name (must match exactly one person in your records)")
    parser.add_argument("--grant", choices=list(records.GRANT_CHANNELS),
                        help="record new consent for this one channel")
    parser.add_argument("--source", help="with --grant: where the yes came from, in plain words")
    parser.add_argument("--date", help="with --grant: when they said yes (2026-11-16 or 2026-11-16T09:05); default now")
    parser.add_argument("--wording-ref", help="with --grant: the consent wording they agreed to, from "
                                              "rules/consent-wording.md (only when they did)")
    parser.add_argument("--dnc", choices=list(records.DNC_VALUES), help="set their Do Not Call status to this")
    parser.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")
    args = parser.parse_args(argv)

    out = {"ok": False, "dry_run": bool(args.dry_run)}
    try:
        if bool(args.grant) == bool(args.dnc):
            raise BadArgs("Use one of --grant CHANNEL or --dnc VALUE.")
        if not any((args.person_id, args.phone, args.email, args.name)):
            raise BadArgs("Say who: --person-id, --phone, --email or --name.")
        if args.dnc and (args.source or args.date or args.wording_ref):
            raise BadArgs("--source, --date and --wording-ref go with --grant, not --dnc.")
        try:
            records.parse_now(args.now)
        except ValueError as exc:
            raise BadArgs(str(exc))
        lines = run_grant(args, out) if args.grant else run_dnc(args, out)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except Problem as exc:
        out.update({"ok": False, "error": str(exc)})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(str(exc) + "\n")
        return 1
    except records.UnreadableFileError as exc:
        out.update({"ok": False, "error": "%s %s" % (exc.reason, exc.fix)})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(out["error"] + "\n")
        return 1
    except (OSError, TimeoutError) as exc:
        out.update({"ok": False, "error": "I couldn't save it (%s), so nothing changed. Check the folder isn't "
                                          "read-only and the file isn't open in another program, then try again."
                                          % exc.__class__.__name__})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(out["error"] + "\n")
        return 1
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
