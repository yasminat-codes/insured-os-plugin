"""Read, check and change the agent's own profile, one fact at a time.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_profile.py summary [--json]
    scripts/run scripts/cli/ios_profile.py validate [--today YYYY-MM-DD] [--json]
    scripts/run scripts/cli/ios_profile.py scan [--json]
    scripts/run scripts/cli/ios_profile.py set KEY VALUE [--add | --remove] [--as-given] [--dry-run] [--json]
    scripts/run scripts/cli/ios_profile.py add-state FL W123456 [--expires 2028-06-30] [--lines "Life"] [--as-given]
        [--confirmed]
    scripts/run scripts/cli/ios_profile.py remove-state FL --confirmed
    scripts/run scripts/cli/ios_profile.py state-rules FL
    scripts/run scripts/cli/ios_profile.py calls-into FL
    scripts/run scripts/cli/ios_profile.py add-carrier --name "Americo" [--products "final expense"]
        [--level 100] [--writing-number -] [--states FL,PA] [--notes "..."]
    scripts/run scripts/cli/ios_profile.py disclaimer --name "CA license" --text - [--where "Emails"]
        [--required-by "California"] --confirmed
    scripts/run scripts/cli/ios_profile.py disclaimer --remove "Old footer" --confirmed
    scripts/run scripts/cli/ios_profile.py about --section "My story" --text -
    scripts/run scripts/cli/ios_profile.py headshot --file <photo> [--strip-location]
Every command takes --data-dir "<folder>" (or --data-folder); otherwise Insured OS finds the folder.

What each does:
  summary       what's on file: name, NPN, states with license numbers and end dates, carriers,
                products, contact details, dates, disclaimers and whether the voice is done.
                Writing numbers are never printed, only "on file (private)".
  validate      prints "missing: <key>" for each required fact that's blank (name, npn, states,
                products, time_zone, and a license number for each state), then problems,
                anything expired or ending within 60 days, and good-to-have facts still blank.
                Exits 0 when nothing is missing and there are no problems, 1 otherwise.
  scan          looks through the data folder for anything shaped like a Social Security number,
                a password value or a bank number, and prints only the file and the kind of
                thing, never the value. Exit 0 when clean, 1 when something is found. Use it to
                check that a secret the agent typed wasn't saved, instead of searching for it.
  set           one flat field of agent/profile.md (name, goes_by, agency_name, mode, upline, imo,
                npn, time_zone, phone, email, website, mailing_address, eo_expires, aml_completed,
                annuity_bi_training, work_hours, full_or_part_time) or a list (products, sells_by,
                languages, comma separated; --add or --remove changes just those items and keeps
                the rest). "How I work" (D47): role and typical_day (text), time_drains and
                wants_off_plate (lists, like products). "How I want the AI to work" (D52), each
                one of a few answers or blank: ai_mode (draft-and-ask or
                do-routine-with-approval), answer_length (short or detailed), explain_level
                (new, some or daily) and check_in (before-each-step or at-the-end).
                Dates are YYYY-MM-DD; an E&O date in the past or within 60 days is pointed out. The training dates also update agent/licenses.md. A value that looks
                like a placeholder (an NPN of 0000000) is not saved: ask the agent once, then run
                again with --as-given if they say it's right.
  add-state     adds a licensed state, or changes its license number or end date (blank keeps
                what's on file), in agent/profile.md, then brings agent/licenses.md and
                rules/states.md in line with the profile, and prints what that state's rules
                mean for calls, texts and emails. Replacing a license number already on file
                needs --confirmed (the agent's yes); without it nothing is written, exit 1.
                A number or end date already in agent/licenses.md counts as on file: a blank
                never wipes it (every other column and row stays too), it is read back for the
                agent to confirm, and replacing it needs --confirmed. When a replaced California number still shows in a disclaimer, it says so.
  remove-state  takes a state off the licensed list (agent/profile.md, agent/licenses.md) and
                marks it not licensed in rules/states.md. Needs --confirmed.
  state-rules   prints a state's rules in plain words, from the rules the compliance check uses.
  calls-into    adds a state to states_called_into in rules/compliance-profile.md (only adds).
                While the compliance profile isn't finished, the state is only noted for setup's
                compliance step, so the check keeps its safest settings.
  add-carrier   adds or updates a carrier in agent/carriers.md. The writing number goes in its
                private column ("-" reads it from standard input, so it isn't in the command line).
  disclaimer    adds or changes one disclaimer in agent/disclaimers.md, word for word ("-" reads
                the text from standard input), or --remove one. Every change needs --confirmed
                (the agent's yes); without it nothing is written and the before and after are
                shown, exit 1. Refused when it would take a license number off emails (or the
                website) for a state that requires it (California), and when the text holds a
                writing number or a Social Security number, password or bank number.
  about         replaces the text under one heading of the About me part of agent/profile.md.
  headshot      copies a photo to agent/headshot.<ext> (the one before is kept as headshot-previous).
                --strip-location leaves out the photo's metadata, where a phone keeps GPS location.

--dry-run shows what would change and writes nothing. Nothing is ever written inside the plugin
folder, and no Social Security number, password or bank number is ever saved.

Exit codes: 0 done (or validate found nothing missing), 1 something to fix or ask, or a change
that needs the agent's yes (nothing was written), 2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths, profile  # noqa: E402


class BadArgs(Exception):
    """Exit 2."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _data_folder(arg):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise BadArgs("There's no folder at %s." % target)
        if paths.is_inside_plugin(target) and not (target / "agent" / "profile.md").is_file():
            raise profile.ProfileError("That folder is inside the plugin, and Insured OS never saves there. "
                                       "Use the agent's data folder.")
        if not paths.looks_like_data_folder(target) and not (target / "agent" / "profile.md").is_file():
            raise profile.ProfileError("%s isn't an Insured OS folder (no settings.json and no agent/profile.md), "
                                       "so I didn't change anything." % target)
        return target
    try:
        found = paths.find_data_folder()
    except Exception:  # noqa: BLE001
        found = None
    if found is None:
        raise profile.ProfileError("I can't find your Insured OS folder yet. Run setup to make it, "
                                   "or pass --data-dir with the folder.")
    return found


def _writable(folder):
    if paths.is_inside_plugin(folder):
        raise profile.ProfileError("That folder is inside the plugin, and Insured OS never saves there. "
                                   "Use the agent's data folder.")


def _stdin_or(value):
    if value == "-":
        data = sys.stdin.read()
        return data.lstrip("﻿").strip()
    return value or ""


def _out(obj, as_json, lines):
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)


def _show(v):
    if isinstance(v, list):
        return "[%s]" % ", ".join(str(x) for x in v) if v else "blank"
    return '"%s"' % v if v not in (None, "") else "blank"


# ------------------------------------------------------------------ commands


def cmd_summary(args, folder):
    s = profile.summary(folder, today=args.today)
    f = s["facts"]
    lines = []
    who = f.get("name") or "(no name yet)"
    if f.get("goes_by"):
        who += " (signs as %s)" % f["goes_by"]
    lines.append("Name: " + who)
    for key, label in (("agency_name", "Agency"), ("mode", "Works as"), ("imo", "IMO or FMO"), ("upline", "Upline"),
                       ("npn", "NPN")):
        lines.append("%s: %s" % (label, f.get(key) or "not on file"))
    if s["states"]:
        lines.append("Licensed in:")
        for st in s["states"]:
            lines.append("  %s (%s): license %s, %s" % (st["name"], st["state"], st["license_number"] or "number not on file",
                                                       ("ends " + st["expires"]) if st["expires"] else "end date not on file"))
    else:
        lines.append("Licensed in: not on file")
    if s["carriers"]:
        lines.append("Carriers:")
        for c in s["carriers"]:
            bits = [b for b in (c["products"], ("contract level " + c["contract_level"]) if c["contract_level"] else "",
                                ("appointed in " + c["appointed_in"]) if c["appointed_in"] else "") if b]
            lines.append("  %s%s. Writing number: %s" % (c["carrier"], (": " + ", ".join(bits)) if bits else "",
                                                       c["writing_number"]))
    else:
        lines.append("Carriers: none on file")
    for key, label in (("products", "Sells"), ("sells_by", "Meets clients by"), ("languages", "Languages"),
                       ("time_zone", "Time zone"), ("phone", "Phone"), ("email", "Email"), ("website", "Website"),
                       ("mailing_address", "Mailing address"), ("eo_expires", "E&O ends"),
                       ("aml_completed", "AML training done"), ("annuity_bi_training", "Annuity best-interest training done")):
        v = f.get(key)
        if isinstance(v, list):
            v = ", ".join(v)
        lines.append("%s: %s" % (label, v or "not on file"))
    lines.append("Disclaimers: %d on file" % len(s["disclaimers"]))
    voice = s["voice"]
    lines.append("Voice: %s" % (("%s, approved %s" % (voice["strength"], voice["approved"])) if voice["done"] else "not set up yet"))
    lines.append("Headshot: %s" % (("agent/" + s["headshot"]) if s["headshot"] else "none on file"))
    for key, label in (("missing", "Missing"), ("problems", "To fix"), ("expired", "Expired"), ("soon", "Ending soon")):
        if s[key]:
            lines.append("%s: %s" % (label, "; ".join(s[key])))
    if "annuity_bi_training" in s.get("blocking", []):
        lines.append("Blocking: annuity cases can't go ahead until your annuity best-interest training date is on file.")
    if s["later"]:
        lines.append("Good to add later: %s" % "; ".join(s["later"]))
    _out(s, args.json, lines)
    return 0


def cmd_scan(args, folder):
    found = profile.scan_secrets(folder)
    if not found:
        lines = ["Nothing shaped like a Social Security number, password or bank number is in your Insured OS files."]
    else:
        lines = ["%s looks like it has %s in it. Open it and take it out." % (f["file"], f["kind"]) for f in found]
    _out({"clean": not found, "found": found}, args.json, lines)
    return 0 if not found else 1


def cmd_validate(args, folder):
    r = profile.validate_profile(folder, today=args.today)
    lines = ["missing: %s" % m for m in r["missing"]]
    lines += ["problem: %s" % p for p in r["problems"]]
    lines += ["expired: %s" % e for e in r["expired"]]
    lines += ["ending soon: %s" % e for e in r["soon"]]
    lines += ["blocking: %s (annuity cases are blocked until it's on file)" % k for k in r.get("blocking", [])]
    lines += ["later: %s" % k for k in r["later"]]
    if r["ok"]:
        lines.insert(0, "The profile has everything the drafts and the check need.")
    _out(r, args.json, lines)
    return 0 if r["ok"] else 1


def cmd_set(args, folder):
    _writable(folder)
    value = _stdin_or(args.value)
    mode = "add" if args.add else ("remove" if args.remove else "replace")
    r = profile.set_field(folder, args.key, value, as_given=args.as_given, dry_run=args.dry_run, mode=mode,
                          today=args.today)
    if r["check"] and not r["written"] and not args.as_given:
        lines = ["Nothing saved yet: %s looks off (%s). Ask the agent once; if it's right, run this again with --as-given."
                 % (args.key, r["check"])]
        _out(r, args.json, lines)
        return 1
    if not r["changed"]:
        lines = ["%s is already %s. Nothing changed." % (args.key, _show(r["new"]))]
    elif args.dry_run:
        lines = ["Would change %s from %s to %s. Nothing written (dry run)." % (args.key, _show(r["old"]), _show(r["new"]))]
    else:
        lines = ["Changed %s from %s to %s." % (args.key, _show(r["old"]), _show(r["new"]))]
    lines += _date_lines(r.get("date_note"), "That date")
    _out(r, args.json, lines)
    return 0


def _date_lines(note, what):
    if note == "past":
        return ["%s is already in the past. Tell the agent, and ask whether it's renewed." % what]
    if note == "soon":
        return ["%s is within 60 days. Tell the agent so they can renew in time." % what]
    if note == "future":
        return ["%s hasn't happened yet. Check it's the day it was done." % what]
    return []


def cmd_add_state(args, folder):
    _writable(folder)
    r = profile.add_state(folder, args.state, args.license_number or "", args.expires or "", args.lines or "",
                          as_given=args.as_given, confirmed=args.confirmed, dry_run=args.dry_run, today=args.today)
    if r["check"] and not r["written"] and not args.as_given and r["new"] is None:
        _out(r, args.json, ["Nothing saved yet: the license number looks off (%s). Ask the agent once; if it's right, "
                            "run this again with --as-given." % r["check"]])
        return 1
    name, code, new, old = r["name"], r["state"], r["new"], r["old"]
    if r["needs_yes"]:
        _out(r, args.json, ["Nothing saved yet: this replaces the %s license number on file." % name,
                            "Before: %s" % (old.get("license_number") or "blank"),
                            "After: %s" % (new.get("license_number") or "blank"),
                            "Ask the agent to confirm; on a yes, run this again with --confirmed."])
        return 1
    if r["added"]:
        head = "%s %s (%s), license %s, %s." % ("Would add" if args.dry_run else "Added", name, code,
                                                new["license_number"] or "number not given yet",
                                                ("ends " + new["expires"]) if new["expires"] else "end date not given yet")
    elif r["changed"]:
        bits = []
        if new.get("license_number") != old.get("license_number"):
            bits.append("license %s (was %s)" % (new["license_number"] or "blank", old.get("license_number") or "blank"))
        if new.get("expires") != old.get("expires"):
            bits.append("ends %s (was %s)" % (new["expires"] or "blank", old.get("expires") or "blank"))
        head = "%s %s: %s." % ("Would update" if args.dry_run else "Updated", name, ", ".join(bits))
    else:
        head = "%s is already on file with those details. Nothing changed." % name
    lines = [head]
    elsewhere = r.get("on_file_elsewhere") or {}
    if elsewhere:
        lines.append("Your licenses list already shows %s for %s; I kept it. Read it back and ask the agent "
                     "if it's right. On a yes, run add-state %s %s%s to put it in the profile too." % (
                         " and ".join(x for x in (
                             ("license number " + elsewhere["license_number"]) if elsewhere.get("license_number") else "",
                             ("end date " + elsewhere["expires"]) if elsewhere.get("expires") else "") if x),
                         name, code, elsewhere.get("license_number") or new.get("license_number") or "",
                         (" --expires " + elsewhere["expires"]) if elsewhere.get("expires") else ""))
    if not new.get("license_number") and not elsewhere.get("license_number"):
        lines.append("The license number is blank. Ask for it; never guess it.")
    if not new.get("expires") and not elsewhere.get("expires"):
        lines.append("The end date is blank. Ask for it so I can remind you before it runs out.")
    lines += _date_lines(r.get("date_note"), "The %s end date" % name)
    for d in r.get("stale_disclaimers") or []:
        lines.append("Your disclaimer \"%s\" still shows the old %s license number. Offer to update it "
                     "(a disclaimer change, so it needs the agent's yes)." % (d, name))
    lines.append("What %s's rules mean for you:" % name)
    lines += ["- " + n for n in r["notes"]]
    _out(r, args.json, lines)
    return 0


def cmd_remove_state(args, folder):
    _writable(folder)
    r = profile.remove_state(folder, args.state, confirmed=args.confirmed, dry_run=args.dry_run)
    if r["old"] is None:
        lines = ["%s isn't on your licensed list. Nothing changed." % r["name"]]
    elif r["needs_yes"]:
        if r.get("last"):
            _out(r, args.json, ["Nothing changed yet: removing %s, the last state on your licensed list, means "
                                "quotes and sales messages are blocked everywhere until you add the state you're "
                                "licensed in now. Ask the agent to confirm; on a yes, run this again with --confirmed."
                                % r["name"]])
        else:
            _out(r, args.json, ["Nothing changed yet: removing %s means quotes there get blocked and sales messages "
                                "warn. Ask the agent to confirm; on a yes, run this again with --confirmed." % r["name"]])
        return 1
    elif r.get("last"):
        lines = ["%s %s from your licensed states. That was the last one, so the check now treats you as licensed "
                 "nowhere: quotes and sales messages to every state are blocked until you add the state you're "
                 "licensed in now (add-state). Service messages to your clients still go." % (
                     "Would remove" if args.dry_run else "Removed", r["name"])]
    else:
        lines = ["%s %s from your licensed states. The check now treats %s as a state you're not licensed in: "
                 "quotes there are blocked and sales messages get a warning." % (
                     "Would remove" if args.dry_run else "Removed", r["name"], r["name"])]
    _out(r, args.json, lines)
    return 0


def cmd_state_rules(args, folder):
    code = profile.state_code(args.state)
    if not code:
        raise BadArgs("%r isn't a US state I know." % args.state)
    notes = profile.state_notes(code, folder)
    _out({"state": code, "name": profile.state_name(code), "notes": notes}, args.json,
         ["%s:" % profile.state_name(code)] + ["- " + n for n in notes])
    return 0


def cmd_calls_into(args, folder):
    _writable(folder)
    r = profile.calls_into(folder, args.state, dry_run=args.dry_run)
    name = profile.state_name(r["state"])
    if r.get("waiting"):
        lines = ["Your compliance profile isn't finished, so I noted %s for setup's compliance step instead of adding it "
                 "now. Until that step is done, the check keeps its safest settings." % name]
    elif not r["added"] and not args.dry_run:
        lines = ["%s is already on the states you call or text into." % name]
    else:
        lines = ["%s %s to the states you call or text into: %s." % ("Would add" if args.dry_run else "Added", name,
                                                                   ", ".join(r["states_called_into"]))]
    _out(r, args.json, lines)
    return 0


def cmd_add_carrier(args, folder):
    _writable(folder)
    wn = _stdin_or(args.writing_number) if args.writing_number else ""
    r = profile.add_carrier(folder, args.name, args.products or "", args.level or "", wn, args.states or "",
                            args.notes or "", dry_run=args.dry_run)
    verb = {"added": "Added", "updated": "Updated", "same": "No change to", "would add": "Would add",
            "would update": "Would update"}.get(r["status"], "Saved")
    lines = ["%s %s in your carriers." % (verb, r["carrier"]),
             "Writing number: %s" % ("on file, kept private (it never goes in a message, post or page)"
                                     if r["writing_number_on_file"] else "not on file")]
    _out(r, args.json, lines)
    return 0


def cmd_disclaimer(args, folder):
    _writable(folder)
    if args.remove:
        r = profile.remove_disclaimer(folder, args.remove, confirmed=args.confirmed, dry_run=args.dry_run)
        if r.get("needs_yes"):
            _out(r, args.json, ["Nothing changed yet: this removes the disclaimer \"%s\":" % r["name"], "Before: " + r["old"],
                                "Ask the agent to confirm; on a yes, run this again with --confirmed."])
            return 1
        lines = [("Removed the disclaimer \"%s\"." % r["name"]) if r["status"] == "removed" else
                 ("Would remove the disclaimer \"%s\"." % r["name"]) if r["status"] == "would remove" else
                 ("There's no disclaimer called \"%s\". Nothing changed." % r["name"])]
        _out(r, args.json, lines)
        return 0
    if not args.name or args.text is None:
        raise BadArgs("disclaimer needs --name and --text (or --remove NAME).")
    text = _stdin_or(args.text)
    r = profile.set_disclaimer(folder, args.name, text, args.where or "", args.required_by or "",
                               confirmed=args.confirmed, dry_run=args.dry_run)
    if r.get("needs_yes"):
        lines = ["Nothing saved yet: disclaimers go into every draft, so the agent says yes first."]
        lines.append("Before: " + (r["old"] or "(new disclaimer)"))
        lines.append("After: " + r["new"])
        if r["where"] != r["old_where"] and r["old_where"]:
            lines.append("Where it goes: %s (was %s)" % (r["where"], r["old_where"]))
        lines.append("Ask the agent to confirm; on a yes, run this again with --confirmed.")
        _out(r, args.json, lines)
        return 1
    verb = {"added": "Added", "updated": "Changed", "same": "No change to", "would add": "Would add",
            "would update": "Would change"}.get(r["status"], "Saved")
    lines = ["%s the disclaimer \"%s\"." % (verb, r["name"])]
    if r["old"] and r["old"] != r["new"]:
        lines.append("Before: " + r["old"])
    lines.append("Now: " + r["new"])
    _out(r, args.json, lines)
    return 0


def cmd_about(args, folder):
    _writable(folder)
    r = profile.set_section(folder, args.section, _stdin_or(args.text), dry_run=args.dry_run)
    lines = [("%s \"%s\" in your About me." % ("Would update" if args.dry_run else "Updated", r["heading"]))
             if r["changed"] else ("\"%s\" already says that. Nothing changed." % r["heading"])]
    _out(r, args.json, lines)
    return 0


def cmd_headshot(args, folder):
    _writable(folder)
    r = profile.set_headshot(folder, args.file, strip_location=args.strip_location, dry_run=args.dry_run)
    lines = ["%s your headshot as %s." % ("Would save" if args.dry_run else "Saved", r["saved"])]
    if r["location_stripped"]:
        lines.append("The photo's location details were left out.")
    elif not args.strip_location:
        lines.append("Phone photos can carry the place they were taken. This one goes on public pages; "
                     "offer once to save it again with --strip-location.")
    if r["previous"]:
        lines.append("The one before is kept as %s." % ", ".join(r["previous"]))
    _out(r, args.json, lines)
    return 0


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", "--data-folder", dest="data_dir", help="the agent's data folder")
    common.add_argument("--json", action="store_true", help="machine output")
    common.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    common.add_argument("--today", help="the date to treat as today (YYYY-MM-DD), for end dates")
    p = _Parser(description="Read, check and change the agent's own profile.", formatter_class=argparse.RawDescriptionHelpFormatter,
                epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)
    sub.add_parser("summary", parents=[common], help="what's on file, private fields masked")
    sub.add_parser("validate", parents=[common], help="what's missing or wrong")
    sub.add_parser("scan", parents=[common], help="check no SSN, password or bank number is in the files, without typing it")
    s = sub.add_parser("set", parents=[common], help="change one field")
    s.add_argument("key", help="a profile field, including role, typical_day, time_drains, wants_off_plate, "
                               "ai_mode, answer_length, explain_level and check_in")
    s.add_argument("value", help='the new value ("-" reads standard input; "" clears it)')
    s.add_argument("--as-given", action="store_true", help="save a value that looked like a placeholder, after the agent said it's right")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--add", action="store_true", help="for a list: add these items, keep the rest")
    g.add_argument("--remove", action="store_true", help="for a list: take these items out, keep the rest")
    s = sub.add_parser("add-state", parents=[common], help="add or update a licensed state")
    s.add_argument("state")
    s.add_argument("license_number", nargs="?", default="")
    s.add_argument("--expires", default="")
    s.add_argument("--lines", default="", help="lines of authority, like Life, Accident and Health")
    s.add_argument("--as-given", action="store_true")
    s.add_argument("--confirmed", action="store_true", help="the agent said yes to replacing the license number")
    s = sub.add_parser("remove-state", parents=[common], help="take a state off the licensed list")
    s.add_argument("state")
    s.add_argument("--confirmed", action="store_true", help="the agent said yes")
    s = sub.add_parser("state-rules", parents=[common], help="a state's rules in plain words")
    s.add_argument("state")
    s = sub.add_parser("calls-into", parents=[common], help="add a state you call or text into")
    s.add_argument("state")
    s = sub.add_parser("add-carrier", parents=[common], help="add or update a carrier")
    s.add_argument("--name", required=True)
    s.add_argument("--products", default="")
    s.add_argument("--level", default="")
    s.add_argument("--writing-number", default="", help='"-" reads it from standard input')
    s.add_argument("--states", default="")
    s.add_argument("--notes", default="")
    s = sub.add_parser("disclaimer", parents=[common], help="add, change or remove a disclaimer")
    s.add_argument("--name")
    s.add_argument("--text", help='the exact words ("-" reads standard input)')
    s.add_argument("--where", default="")
    s.add_argument("--required-by", default="")
    s.add_argument("--remove", metavar="NAME")
    s.add_argument("--confirmed", action="store_true", help="the agent said yes to this disclaimer change")
    s = sub.add_parser("about", parents=[common], help="change one part of your About me")
    s.add_argument("--section", required=True)
    s.add_argument("--text", required=True, help='the new text ("-" reads standard input)')
    s = sub.add_parser("headshot", parents=[common], help="save a new headshot")
    s.add_argument("--file", required=True)
    s.add_argument("--strip-location", action="store_true", help="leave out the photo's metadata (GPS location)")
    return p


COMMANDS = {"summary": cmd_summary, "validate": cmd_validate, "scan": cmd_scan, "set": cmd_set, "add-state": cmd_add_state,
            "remove-state": cmd_remove_state, "state-rules": cmd_state_rules, "calls-into": cmd_calls_into,
            "add-carrier": cmd_add_carrier, "disclaimer": cmd_disclaimer, "about": cmd_about, "headshot": cmd_headshot}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        if args.today:
            try:
                profile._today(args.today)  # noqa: SLF001
            except ValueError:
                raise BadArgs("--today needs a date like 2026-11-16.")
        folder = _data_folder(args.data_dir)
        return COMMANDS[args.cmd](args, folder)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except profile.ProfileError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
