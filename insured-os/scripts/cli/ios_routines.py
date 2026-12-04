"""Suggest, record and list the agent's routines: scheduled tasks that prepare work (D-D).

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_routines.py suggest --data-dir "<folder>" --json
    scripts/run scripts/cli/ios_routines.py record --data-dir "<folder>" --id morning-brief \
        --cadence-json '{"kind": "weekdays", "times": ["07:30"]}' --how tool
    scripts/run scripts/cli/ios_routines.py list --data-dir "<folder>" --json

suggest  up to 4 routines from what's on file (the profile's work hours,
         typical day, time drains, what they want off their plate and time
         zone; tools.md; settings.json's CRM, backup frequency and lane),
         leaving out any already recorded (the backup made in step 0, say).
         Each: id, name, cadence {kind, times, day for weekly}, why (one
         line), prompt (fixed text: never built from client data) and
         recommended. Saves nothing.
record   saves one routine the agent ticked and set up, in settings.json
         routines.created (id, name, cadence, how, created_at), and sets
         routines.offered. The same id replaces the older entry. --how is
         tool (Claude scheduled it) or by-hand (the agent did it).
list     the routines on file and whether the offer was made.

Routines prepare briefs, lists and drafts that wait in drafts/pending for
the agent's okay. They never send, post or book anything.

--data-dir is optional: without it Insured OS finds the folder the usual way.
--json prints JSON instead of plain lines.
Exit codes: 0 done, 1 something stopped it (no folder, a file that can't be
read or saved), 2 a bad command or value.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import routines, settings  # noqa: E402
from ios_settings import _find_folder  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _when(cadence) -> str:
    kind = cadence.get("kind")
    times = " and ".join(cadence.get("times") or [])
    if kind == "weekly":
        return "every %s at %s" % (str(cadence.get("day", "")).capitalize(), times)
    words = {"weekdays": "weekdays", "daily": "every day", "twice-daily": "twice a day",
             "every-3-days": "every 3 days"}.get(kind, kind)
    return "%s at %s" % (words, times)


def main(argv=None) -> int:
    parser = _Parser(description="Suggest, record and list Insured OS routines.")
    parser.add_argument("command", choices=["suggest", "record", "list"])
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--id", dest="rid", help="record: the routine's id, like morning-brief")
    parser.add_argument("--cadence-json", help='record: the schedule, like {"kind": "weekdays", "times": ["07:30"]}')
    parser.add_argument("--how", help="record: tool or by-hand")
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    if args.command != "record" and (args.rid or args.cadence_json or args.how):
        sys.stderr.write("That didn't work: --id, --cadence-json and --how only go with record.\n")
        return 2
    cadence = None
    if args.command == "record":
        if not (args.rid and args.cadence_json and args.how):
            sys.stderr.write("That didn't work: record needs --id, --cadence-json and --how.\n")
            return 2
        try:
            cadence = json.loads(args.cadence_json)
        except ValueError:
            sys.stderr.write("That didn't work: --cadence-json isn't readable JSON.\n")
            return 2

    data_dir, problem = _find_folder(args.data_dir)
    if data_dir is None:
        sys.stderr.write(problem + "\n")
        return 1
    try:
        if args.command == "suggest":
            out = routines.suggest(data_dir)
            lines = ["%s: %s. %s" % (s["name"], _when(s["cadence"]), s["why"]) for s in out["suggestions"]]
        elif args.command == "record":
            out = routines.record(data_dir, args.rid, cadence, args.how)
            lines = ["Saved: %s, %s." % (out["name"], _when(out["cadence"]))]
        else:
            out = routines.list_routines(data_dir)
            lines = ["%s: %s." % (r.get("name", r.get("id")), _when(r.get("cadence") or {}))
                     for r in out["created"]] or ["No routines are set up yet."]
    except routines.RoutineError as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except settings.SettingsError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    except TimeoutError:
        sys.stderr.write("settings.json is busy: another Insured OS task is saving it. Try again in a moment.\n")
        return 1
    except OSError as exc:
        sys.stderr.write("I couldn't save your routine (%s). Check the folder isn't read-only.\n"
                         % exc.__class__.__name__)
        return 1
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
