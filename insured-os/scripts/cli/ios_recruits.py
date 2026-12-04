"""The basic recruit tracker (recruiting skill, Core): add a recruit, move a stage, add a note, see who's where.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_recruits.py add --name "Maria Lopez" --state TX --how-met "church friend" \
        --phone 555-010-0155 --next-step "coffee to talk it through" --next-step-date thursday
    scripts/run scripts/cli/ios_recruits.py update --recruit "Maria Lopez" --stage studying
    scripts/run scripts/cli/ios_recruits.py update --recruit Maria --stage contracted --carrier "Example Life"
    scripts/run scripts/cli/ios_recruits.py update --recruit Maria --note "Signed up for the pre-licensing course"
    scripts/run scripts/cli/ios_recruits.py board
    scripts/run scripts/cli/ios_recruits.py show --recruit Maria
    scripts/run scripts/cli/ios_recruits.py scan --recruit Maria <<'EOF'
    <the draft's final words, after humanizer and before compliance-guard>
    EOF
    scripts/run scripts/cli/ios_recruits.py stages

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> to stand in for the clock (dates
and weekdays come from it), --dry-run to write nothing. JSON is always printed, on one line. Every answer has
"say": the plain lines the reply uses, word for word.

What it writes: one note per recruit, recruits/<name>.md in the data folder (never a second note for the same
person; earlier update lines are never changed). It never sends, books or schedules anything, and it never
records a stop (ios_optout.py) or consent (ios_consent.py): those go through compliance-guard, and the
recruit's id (person_id on the note, R-<name>) is what they take.

Exit codes: 0 done (a refusal with a plain reason is still 0 with "result": "refused"), 1 the folder or a
file can't be read or written, 2 bad arguments.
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

from insured_os import paths, records, recruits  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args) -> Path:
    if args.data_dir:
        p = Path(args.data_dir).expanduser()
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


def _common(p):
    p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--now", help="the time to treat as now (2026-11-22T09:10:00-05:00)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")


def _fields(p):
    p.add_argument("--state", help="two-letter code of the state they live in (used for texting and calling hours)")
    p.add_argument("--state-confirmed", action="store_true",
                   help="the agent said this person really lives in --state, though a client or lead record differs")
    p.add_argument("--licensing-state", dest="licensing_state",
                   help="two-letter code of the state they plan to get (or got) licensed in (default: where they live)")
    p.add_argument("--how-met", help="how you met, in a few words")
    p.add_argument("--phone")
    p.add_argument("--email")
    p.add_argument("--next-step", help="the next step, in a few words (a plan, never a booked meeting)")
    p.add_argument("--next-step-date", help="the day for it: a date or words like thursday or tomorrow")
    p.add_argument("--note", help="one line worth keeping, added as a dated update")


def build_parser():
    ap = _Parser(description="The basic recruit tracker: recruits and their stage.")
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("add", help="add one recruit (never a second note for the same person)")
    _common(a)
    a.add_argument("--name", required=True)
    a.add_argument("--stage", default="", help="their stage (default: interested)")
    _fields(a)
    a.add_argument("--confirmed-new", action="store_true",
                   help="after the agent said it's a different person: add a second note even though a name, "
                        "phone or email matches one on file")
    u = sub.add_parser("update", help="move a stage, change a field or add a dated note")
    _common(u)
    u.add_argument("--recruit", required=True, help="their name, first name or id (R-...)")
    u.add_argument("--stage", default="")
    u.add_argument("--carrier", default="", help="with --stage contracted: the carrier they're appointed with")
    _fields(u)
    b = sub.add_parser("board", help="who's where, by stage")
    _common(b)
    s = sub.add_parser("show", help="one recruit, with stops and consent on file")
    _common(s)
    s.add_argument("--recruit", required=True)
    c = sub.add_parser("scan", help="check a draft's words (on standard input) for income talk and, for a "
                                    "recruit who can't sell yet, selling, quoting or advising")
    _common(c)
    c.add_argument("--recruit", default="", help="who it's to (leave out for a post about recruiting)")
    sub.add_parser("stages", help="the tracker's stages")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    if args.cmd == "stages":
        return _emit({"result": "ok", "stages": recruits.stages()})
    data_dir = _folder(args)
    now = _now(args, data_dir)
    try:
        if args.cmd == "add":
            return _emit(recruits.add(data_dir, args.name, stage=args.stage, state=args.state or "",
                                      licensing_state=args.licensing_state or "",
                                      how_met=args.how_met or "", phone=args.phone or "", email=args.email or "",
                                      next_step=args.next_step or "", next_step_date=args.next_step_date or "",
                                      note=args.note or "", now=now, dry_run=args.dry_run,
                                      confirmed_new=args.confirmed_new, state_confirmed=args.state_confirmed))
        if args.cmd == "update":
            return _emit(recruits.update(data_dir, args.recruit, stage=args.stage, carrier=args.carrier,
                                         note=args.note or "", now=now, dry_run=args.dry_run,
                                         state=args.state, state_confirmed=args.state_confirmed,
                                         licensing_state=args.licensing_state, how_met=args.how_met, phone=args.phone,
                                         email=args.email, next_step=args.next_step,
                                         next_step_date=args.next_step_date))
        if args.cmd == "board":
            return _emit(recruits.board(data_dir, now=now))
        if args.cmd == "scan":
            return _emit(recruits.scan(data_dir, sys.stdin.read(), args.recruit))
        if args.cmd == "show":
            return _emit(recruits.show(data_dir, args.recruit, now=now))
    except recruits.RecruitChoice as exc:
        return _emit({"result": "question", "message": str(exc), "say": [str(exc)], "choices": exc.choices,
                      "how": "Ask which one (no option marked recommended), then run it again with their id."})
    except recruits.RecruitError as exc:
        return _emit({"result": "refused", "message": str(exc), "say": [str(exc)]})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't save that (%s). Close the file if it's open "
                                                    "somewhere else and try again." % exc.__class__.__name__}, 1)
    return 2


if __name__ == "__main__":
    sys.exit(main())
