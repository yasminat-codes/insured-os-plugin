"""Build and check the agent's start-here file (CLAUDE.md and AGENTS.md in their data folder).

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_context.py build
    scripts/run scripts/cli/ios_context.py check --json
    scripts/run scripts/cli/ios_context.py summary --max-chars 9000
    scripts/run scripts/cli/ios_context.py checkin --leads 12 --appointments 5 --apps 2 --admin-hours 8
    scripts/run scripts/cli/ios_context.py checkin-status --json
    scripts/run scripts/cli/ios_context.py set --file business --set baseline.leads_per_week=12
    scripts/run scripts/cli/ios_context.py set --file brand --set 'colors=[{"name": "Forest", "hex": "#1B4332"}]'

build    writes CLAUDE.md and AGENTS.md (the same text) at the root of the data
         folder, from agent/profile.md, agent/brand-voice.md, agent/business.md
         (or agent/goals.md in an older folder), agent/brand.md, agent/tools.md,
         the compliance profile's frontmatter and settings.json. Run it after any
         change to one of those files. It never reads clients, leads, cases or
         logs, and never writes an NPN, license number, writing number, phone,
         email or mailing address. A file that's missing or still blank is
         listed as "not set up yet".
check    word counts against the budgets (profile 250, business 300, brand 150,
         tools 150 words, start-here about 400 words and 9,000 characters at
         most). Over budget is a warning to tighten the file, never a block.
summary  prints the start-here text, cut at a line boundary to fit --max-chars
         (9,000 at most), with a last line saying when it was shortened.
checkin  adds one dated row to logs/progress.csv (made with its header the
         first time): --leads, --appointments, --apps, --admin-hours,
         --followup-hours (per week; numbers or blank only, a rough guess is
         fine), --note (kept on one line) and --date (YYYY-MM-DD, default
         today). The only way that file is written (D51).
checkin-status  whether the 30-day or 90-day check-in is due, from the
         starting point (baseline) in agent/business.md and the rows in
         logs/progress.csv: baseline_date, last_checkin, due ("30-day",
         "90-day" or null) and a plain sentence. --now YYYY-MM-DD stands in
         for today. Every command accepts --now, so one "today" can go to
         each call; checkin uses it as the row's date when --date is left
         out, and build, check, summary and set don't depend on the date. It also gives "offer": false when settings.json has
         "checkins_offer": "off" (the agent said stop asking); due is still
         worked out, so a check-in they ask for still works.
set      the safe way to change agent/profile.md, business.md, brand.md or
         tools.md: --file profile|business|brand|tools and one or more
         --set KEY=VALUE. Dotted keys reach inside a small map
         (baseline.leads_per_week, crm.type, fonts.heading). Values that read
         as JSON are saved as that (12, ["a", "b"], [{"name": "Forest",
         "hex": "#1B4332"}]), anything else as text. Only keys in the file's
         template are allowed. The body text is never touched, a missing file
         is made from its template, and email_signature keeps its line breaks
         (saved as \n in double quotes). Profile keys go through the same
         checks as ios_profile.py set; npn, states, carriers, phone, email and
         mailing_address are refused here (use ios_profile.py for those).
         Run build afterwards so the start-here file picks up the change.

Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
--data-dir must already be an Insured OS folder (settings.json from Insured OS
plus a logs folder). Anything else is refused and nothing is written.
--json prints the result as JSON.

Exit codes: 0 done (over budget is still 0), 1 something is wrong (no folder,
a broken file), 2 bad command (or a check-in value that isn't a number).
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import context, paths  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _find_folder(arg):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            return None, "There's no folder at %s." % target
        return target, ""
    found = paths.find_data_folder()
    if found is not None:
        return found, ""
    info = paths.explain_data_folder()
    if info["source"] in paths.MANY_SOURCES:
        return None, info["message"] + " Found: " + ", ".join(info["candidates"])
    if info["source"] in (paths.SOURCE_SETTINGS_DAMAGED, paths.SOURCE_POINTER_BROKEN):
        return None, info["message"]
    return None, ("I can't find your Insured OS folder yet. Run setup to make it, "
                  "or pass --data-dir with the folder.")


def _print_build(result) -> None:
    print("Your start-here file is ready (CLAUDE.md and AGENTS.md in your Insured OS folder). "
          "It loads at the start of every session.")
    if result["skipped"]:
        print("Not set up yet: %s." % ", ".join(result["skipped"]))
    for w in result["warnings"]:
        print(w)


def _print_check(result) -> None:
    for info in result["files"].values():
        if not info["exists"]:
            print("%s: not there yet." % info["file"])
            continue
        print("%s: %d of %d words%s" % (info["file"], info["words"], info["budget"],
                                        "" if info["ok"] else " (over budget)"))
    sh = result["start_here"]
    print("Start-here file: %d words (target %d), %d characters (limit %d)%s"
          % (sh["words"], sh["max_words"], sh["chars"], sh["max_chars"], "" if sh["ok"] else " (too long)"))
    if not sh["built"]:
        print("CLAUDE.md isn't built yet. Run build.")
    elif not sh["current"]:
        print("CLAUDE.md is out of date. Run build.")
    for w in result["warnings"]:
        print(w)


def _checkin(args, data_dir) -> int:
    try:
        if args.command == "checkin":
            result = context.checkin(data_dir, leads=args.leads, appointments=args.appointments, apps=args.apps,
                                     admin_hours=args.admin_hours, followup_hours=args.followup_hours,
                                     note=args.note or "", day=args.date if args.date is not None else args.now)
        else:
            result = context.checkin_status(data_dir, now=args.now)
    except context.BadValue as exc:
        sys.stderr.write("That didn't work: %s Nothing was saved.\n" % exc)
        return 2
    except context.ContextError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "checkin":
        print("Saved your check-in for %s in %s." % (result["row"]["date"], result["file"]))
    else:
        print(result["sentence"])
    return 0


def main(argv=None) -> int:
    parser = _Parser(description="Build and check the agent's start-here file.")
    parser.add_argument("command", choices=("build", "check", "summary", "checkin", "checkin-status", "set"))
    parser.add_argument("--file", default=None)
    parser.add_argument("--set", dest="sets", action="append", default=None)
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-chars", type=int, default=context.START_HERE_MAX_CHARS)
    for flag in ("--leads", "--appointments", "--apps", "--admin-hours", "--followup-hours", "--note", "--date",
                 "--now"):
        parser.add_argument(flag, default=None)
    args = parser.parse_args(argv)
    checkin_flags = ("leads", "appointments", "apps", "admin_hours", "followup_hours", "note", "date")
    if args.command != "checkin" and any(getattr(args, f) is not None for f in checkin_flags):
        sys.stderr.write("That didn't work: those values only go with checkin.\n")
        return 2
    if args.command != "set" and (args.file is not None or args.sets is not None):
        sys.stderr.write("That didn't work: --file and --set only go with set.\n")
        return 2
    values = {}
    if args.command == "set":
        if not args.file or not args.sets:
            sys.stderr.write("That didn't work: set needs --file and at least one --set KEY=VALUE.\n")
            return 2
        for item in args.sets:
            key, eq, raw = item.partition("=")
            key = key.strip()
            if not eq or not key or any(not part for part in key.split(".")):
                sys.stderr.write("That didn't work: --set needs KEY=VALUE, for example baseline.leads_per_week=12.\n")
                return 2
            try:
                values[key] = json.loads(raw)
            except ValueError:
                values[key] = raw
    # --now is accepted by every command, so a run can hand the same "today" to each tool. Only checkin
    # (the row's date when --date is left out) and checkin-status use it; the others don't depend on the date.

    if args.max_chars <= 0:
        sys.stderr.write("That didn't work: --max-chars needs a number above 0.\n")
        return 2

    data_dir, problem = _find_folder(args.data_dir)
    if data_dir is None:
        sys.stderr.write(problem + "\n")
        return 1

    if args.command == "summary":
        try:
            context.require_folder(data_dir)  # same refusal as build and check, in plain words
        except context.ContextError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
        text = context.summary_text(data_dir, max_chars=args.max_chars)
        if not text:
            sys.stderr.write("I couldn't read your context files just now, so there's no summary.\n")
            return 1
        if args.json:
            print(json.dumps({"data_dir": str(data_dir), "text": text, "chars": len(text)}, indent=2))
        else:
            sys.stdout.write(text)
        return 0

    if args.command in ("checkin", "checkin-status"):
        return _checkin(args, data_dir)
    if args.command == "set":
        try:
            result = context.set_fields(data_dir, args.file, values)
        except context.BadValue as exc:
            sys.stderr.write("That didn't work: %s Nothing was saved.\n" % exc)
            return 2
        except context.ContextError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        elif result["written"]:
            print("Saved %s in %s. Run build to update the start-here file." % (", ".join(result["changed"]),
                                                                                 result["file"]))
        else:
            print("%s already says that. Nothing changed." % result["file"])
        return 0

    try:
        result = context.build(data_dir) if args.command == "build" else context.check(data_dir)
    except context.ContextError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "build":
        _print_build(result)
    else:
        _print_check(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
