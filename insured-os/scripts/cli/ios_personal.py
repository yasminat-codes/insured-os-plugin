"""Mark a phone or email as personal (family, friends, vendors), so messages to it skip the client check.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_personal.py add "mom@example.com" --note "Mom"
    scripts/run scripts/cli/ios_personal.py remove "mom@example.com"
    scripts/run scripts/cli/ios_personal.py list
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it. Add --json for machine output.

Only add an address when the agent says the person is personal. Someone in the Insured OS records
(a client, lead or recruit) is never treated as personal, and a stop on file always still counts.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import identity, paths, personal  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _folder(arg):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise SystemExit("There's no folder at %s." % target)
        return target
    found = paths.find_data_folder()
    if found is None:
        raise SystemExit("I can't find your Insured OS folder yet. Run setup to make it, or pass --data-dir.")
    return found


def main(argv=None):
    ap = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("add", "remove", "list"))
    ap.add_argument("address", nargs="?", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    data_dir = _folder(args.data_dir)

    if args.action == "list":
        found = personal.load(data_dir)
        print(json.dumps({"personal": found}) if args.json else ("\n".join(found) or "No personal contacts yet."))
        return 0
    if not args.address:
        ap.error("give the phone or email")
    if args.action == "add":
        key = personal.key_for(args.address)
        if not key:
            ap.error("that isn't a phone number or email address")
        person = identity.resolve(data_dir, email=key if "@" in key else None, phone=None if "@" in key else key)
        if person.found:
            msg = ("%s belongs to someone in your Insured OS records, so it stays a client contact. "
                   "Messages to them still go through the check." % key)
            print(json.dumps({"added": False, "address": key, "why": "in_records"}) if args.json else msg)
            return 1
        personal.add(data_dir, key, args.note)
        msg = "Marked %s as personal. Messages to it skip the client check; a stop on file still counts." % key
        print(json.dumps({"added": True, "address": key}) if args.json else msg)
        return 0
    removed = personal.remove(data_dir, args.address)
    msg = "Took %s off your personal list." % args.address if removed else "%s wasn't on your personal list." % args.address
    print(json.dumps({"removed": removed}) if args.json else msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
