"""The meetings tool (meetings skill): after-call capture into the person's record, tasks and stage, and
meeting prep for a lead.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_meetings.py plan --data-dir "<folder>" <<'EOF'
    {"person_id": "PA-002", "met_on": "today", "kind": "call",
     "said": ["Liked the 20-year term options", "Wants to talk it over with Mike tonight"],
     "stop_confirmation": {"answer": "no"},
     "promised": [{"text": "Call Karen back about the term options", "when": "thursday", "channel": "call"}],
     "missing": ["how much coverage Mike has through work"]}
    EOF
    scripts/run scripts/cli/ios_meetings.py save --data-dir "<folder>" --plan-ref plan-1a2b3c4d5e6f <<'EOF'
    (the same disposition, after the agent's okay)
    EOF
    scripts/run scripts/cli/ios_meetings.py prep --person-id PA-L-003
    scripts/run scripts/cli/ios_meetings.py scan --file references/golden/followup-with-med.txt

plan       What saving the disposition (JSON on standard input) would change: the note, private health
           details, tasks with their days, a lead's stage, before and after, and a plan_ref. Writes nothing.
           result is ready (show it to the agent and ask once), already_saved, needs_answer (questions first: an unconfirmed opt-out answer, an unclear day, or a similar task), stop_first (refused, exit 3: record the stop with ios_optout.py first; first_command says how) or refused
           (problems to fix, like a health detail in a note line).
save       After the agent's okay, with --plan-ref <the plan's plan_ref>: saves it once (without the
           plan_ref, or when the disposition changed since, it saves nothing: result needs_okay): the note in the person's record, health details only in a household member's
           private health_notes, tasks through follow-up's task list, the stage. The same meeting saved
           again adds nothing. With a CRM set up, each change gets a local_saved line in
           logs/operations.jsonl; finish each copy with ios_followup.py ops-record (the same --action,
           --target and --source-event the answer lists). Never sends, books or schedules anything.
prep       A short prep sheet for a call with a lead (for a client household: ios_households.py prep).
scan       Health details and private numbers in some words (standard input or --file).

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> to stand in for the clock,
--dry-run (save) to write nothing. JSON is always printed, on one line. The disposition's keys are in
insured_os/meetings.py.

Exit codes: 0 done (a refusal or a question is still 0, with its result), 1 the folder or a file can't be
read or written, 2 bad arguments, 3 plan refused because a confirmed opt-out is not on file yet (result
stop_first): its message names the exact ios_optout.py command to run first.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import followups, households, meetings, migrate, operations, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


_DATA_DIR = None


def _emit(obj, code=0):
    if _DATA_DIR is not None and isinstance(obj, dict):
        try:
            note = migrate.take_upgrade_notice(_DATA_DIR)
        except Exception:  # noqa: BLE001  a notice never stops the answer
            note = None
        if note:
            added = []
            steps = " ".join(note.get("steps") or [])
            if "tasks.csv" in steps:
                added.append("a task list for follow-ups")
            if "operations.jsonl" in steps:
                added.append("a log of what was copied where")
            what = " and ".join(added) if added else "a note of its new version"
            obj["upgraded"] = dict(note, say="I added %s to your folder. Nothing else changed." % what)
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(arg) -> Path:
    if arg:
        p = Path(arg).expanduser()
        if not paths.looks_like_data_folder(p):
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        msg = paths.missing_folder_message() or "I can't find your Insured OS data folder."
        raise SystemExit(_emit({"result": "error", "message": msg}, 1))
    return Path(found).resolve()


def _now(args, data_dir):
    if not getattr(args, "now", None):
        return None
    zone = records._zone(records.agent_zone_name(data_dir))
    try:
        return records.parse_now(args.now, zone)
    except ValueError as exc:
        raise SystemExit(_emit({"result": "error", "message": str(exc)}, 2))


def _disposition():
    raw = sys.stdin.read()
    try:
        d = json.loads(raw)
    except ValueError:
        raise SystemExit(_emit({"result": "error", "message": "The disposition has to be JSON on standard input "
                                                                "(see --help)."}, 2))
    if not isinstance(d, dict):
        raise SystemExit(_emit({"result": "error", "message": "The disposition is one JSON object."}, 2))
    return d


def main(argv=None) -> int:
    global _DATA_DIR
    parser = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
        p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
        p.add_argument("--json", action="store_true", help="print JSON (always on)")

    common(sub.add_parser("plan", help="what saving the disposition would change (writes nothing)"))
    s = sub.add_parser("save", help="save the disposition once (note, health privately, tasks, stage)")
    common(s)
    s.add_argument("--dry-run", action="store_true", help="show what would be saved, write nothing")
    s.add_argument("--plan-ref", default="", help="the plan_ref of the plan the agent saw and okayed")
    pr = sub.add_parser("prep", help="a short prep sheet for a call with a lead")
    common(pr)
    for flag in ("--person-id", "--phone", "--email", "--name"):
        pr.add_argument(flag)
    sc = sub.add_parser("scan", help="health details and private numbers in some words")
    sc.add_argument("--file", help="read the words from this file (else standard input)")
    sc.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    if args.cmd == "scan":
        text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
        return _emit(dict(meetings.scan(text), result="scanned"))
    dd = _folder(args.data_dir)
    _DATA_DIR = dd
    now = _now(args, dd)
    try:
        if args.cmd == "plan":
            planned = meetings._public(meetings.plan(dd, _disposition(), now))
            if planned.get("result") == "stop_first":
                # The confirmed opt-out must be recorded before planning the note.
                sys.stderr.write("%s\n" % planned.get("message", "Record the stop first."))
                return _emit(planned, 3)
            return _emit(planned)
        if args.cmd == "save":
            return _emit(meetings.save(dd, _disposition(), now, dry_run=args.dry_run,
                                       plan_ref_seen=args.plan_ref))
        if args.cmd == "prep":
            return _emit(dict(meetings.lead_prep(dd, args.person_id, args.phone, args.email, args.name, now),
                              result="prep"))
    except (meetings.MeetingError, followups.FollowUpError, households.HouseholdError,
            operations.JournalError, ValueError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except migrate.MigrationError as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": "%s %s" % (exc.reason, exc.fix)}, 1)
    except (OSError, TimeoutError) as exc:
        return _emit({"result": "error", "message": "I couldn't save it (%s). Check the folder isn't read-only and "
                      "the file isn't open in another program, then try again." % exc.__class__.__name__}, 1)
    return 2


if __name__ == "__main__":
    sys.exit(main())
