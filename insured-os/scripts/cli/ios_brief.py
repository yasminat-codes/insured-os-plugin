"""The daily brief tool (daily-brief skill): the morning list, the end-of-day wrap, the week's numbers and
income goal math, read from the agent's own records.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_brief.py render --data-dir "<data folder>" --now 2026-11-16T09:15:00
    scripts/run scripts/cli/ios_brief.py render --data-dir "<data folder>" --today 2026-11-15 --dry-run --text
    scripts/run scripts/cli/ios_brief.py wrap --data-dir "<data folder>" [--save]
    scripts/run scripts/cli/ios_brief.py week --data-dir "<data folder>" [--save]
    scripts/run scripts/cli/ios_brief.py income-goal --monthly 8000 --close-rate 0.25 --avg-premium 1200 \
        --contract-level 0.8 --show-rate 0.7 --contact-to-appt 0.2 [--dial-to-contact 0.1] [--save --data-dir ...]

render: pending cases first, then calls (overdue, due today, new leads, coming up), then birthdays, reviews
and recorded lapses this week, then one line on drafts waiting, approvals that need a fresh check, unclear
sends, unfinished CRM copies and blocked follow-ups. Every person and channel a line names gets its own
compliance check through the engine compliance-guard runs: a touch happening today is checked for now and
logged in the compliance log; a touch planned for a later day, and an approved birthday template, are dry
runs. --dry-run makes every check a dry run and writes nothing at all. A stopped channel never appears.
"top" is the phone-sized view (12 lines at most), "detail" what's below it.

wrap: what got done today, what moved, and first thing tomorrow. week: observed counts since Monday.
--save writes the wrap to reports/daily/<date>-wrap.md or the week to reports/weekly/<monday>-week.md.

income-goal: works back from a monthly goal with the agent's own rates to appointments a week and
conversations (and, with --dial-to-contact, dials) a day. Every figure is labeled an estimate and rounded up.
--placeholder close_rate,show_rate names the inputs the agent picked as stand-ins, so the plan says so.
--save keeps the inputs in skill-state/daily-brief/income-goal.json (the agent's own numbers only).

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> and --today <date> to stand
in for the clock, --text for plain text instead of JSON. Nothing is ever sent, booked or scheduled.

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

from insured_os import brief, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0, text=None):
    if text is not None:
        sys.stdout.write(text.rstrip("\n") + "\n")
    else:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args, required=True):
    if getattr(args, "data_dir", None):
        p = Path(args.data_dir).expanduser()
        if not paths.looks_like_data_folder(p):
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    if not required:
        return None
    found = paths.find_data_folder()
    if found is None:
        msg = paths.missing_folder_message() or "I can't find your Insured OS data folder."
        raise SystemExit(_emit({"result": "error", "message": msg}, 1))
    return Path(found).resolve()


def _common(p, folder=True):
    p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--now", help="the time to treat as now (2026-11-16T09:15:00-05:00)")
    p.add_argument("--today", help="the date to treat as today in your time zone (2026-11-16)")
    p.add_argument("--text", action="store_true", help="plain text instead of JSON")


def build_parser():
    ap = _Parser(description="The daily brief: morning list, end-of-day wrap, the week's numbers, income goal math.")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("render", help="the morning brief, with a check for every person and channel it names")
    _common(r)
    r.add_argument("--dry-run", action="store_true", help="check everything as a dry run and write nothing")
    r.add_argument("--print", dest="print_sheet", action="store_true", help="save today's local printable call sheet")
    r.add_argument("--days", type=int, default=brief.UPCOMING_DAYS, help="how far ahead 'coming up' looks")
    r.add_argument("--no-reminder-mark", action="store_true",
                   help="don't record that today's setup reminder was given")
    r.add_argument("folder", nargs="?", help="the data folder (same as --data-dir)")
    w = sub.add_parser("wrap", help="the end-of-day wrap: done, moved, first thing tomorrow")
    _common(w)
    w.add_argument("--save", action="store_true", help="save it in reports/daily/")
    k = sub.add_parser("week", help="this week's observed numbers")
    _common(k)
    k.add_argument("--save", action="store_true", help="save it in reports/weekly/")
    g = sub.add_parser("income-goal", help="work back from a monthly income goal (an estimate)")
    g.add_argument("--monthly", required=True, help="monthly income goal in dollars")
    g.add_argument("--avg-premium", required=True, help="average annual premium per sale")
    g.add_argument("--contract-level", required=True, help="first-year commission rate, like 0.8 or 80")
    g.add_argument("--close-rate", required=True, help="sales per appointment held, like 0.25")
    g.add_argument("--show-rate", required=True, help="appointments held per appointment booked, like 0.7")
    g.add_argument("--contact-to-appt", required=True, help="appointments booked per conversation, like 0.2")
    g.add_argument("--dial-to-contact", help="conversations per dial, like 0.1 (for dials a day)")
    g.add_argument("--workdays", type=int, default=5)
    g.add_argument("--placeholder", default="",
                   help="inputs the agent chose as placeholders, comma-separated (close_rate,show_rate,...)")
    g.add_argument("--save", action="store_true", help="keep these numbers for the brief")
    g.add_argument("--data-dir")
    g.add_argument("--today")
    g.add_argument("--now")
    g.add_argument("--text", action="store_true")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    try:
        if args.cmd == "income-goal":
            plan = brief.income_goal_plan(args.monthly, args.avg_premium, args.contract_level, args.close_rate,
                                          args.show_rate, args.contact_to_appt, args.dial_to_contact,
                                          workdays=args.workdays,
                                          placeholders=[x for x in args.placeholder.split(",") if x.strip()])
            if args.save:
                data_dir = _folder(args)
                t, _m = brief.clock(data_dir, args.today, args.now)
                f = brief.save_goal(data_dir, plan, t)
                plan["saved"] = str(f.relative_to(data_dir)).replace("\\", "/")
            return _emit(plan, text="\n".join(plan["say"] + [""] + plan["math"]) if args.text else None)
        if args.cmd == "render" and args.folder and not args.data_dir:
            args.data_dir = args.folder
        data_dir = _folder(args)
        if args.cmd == "render":
            if args.print_sheet and args.dry_run:
                raise ValueError("A printable sheet saves a file. Leave out --dry-run to save it.")
            b = brief.morning(data_dir, today=args.today, now=args.now, dry_run=args.dry_run,
                              mark_reminder=not (args.no_reminder_mark or args.print_sheet), horizon_days=args.days)
            if args.print_sheet:
                b["printed"] = str(brief.print_call_sheet(data_dir, b))
            text = brief.render_text(b) if args.text else None
            if text is not None and args.print_sheet:
                text += "\nCall sheet saved to " + b["printed"]
            return _emit(b, text=text)
        if args.cmd == "wrap":
            w = brief.wrap(data_dir, today=args.today, now=args.now, save=args.save)
            return _emit(w, text="\n".join(w["lines"]) if args.text else None)
        if args.cmd == "week":
            k = brief.week(data_dir, today=args.today, now=args.now, save=args.save)
            return _emit(k, text="\n".join(k["lines"]) if args.text else None)
    except brief.BriefError as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except ValueError as exc:
        return _emit({"result": "error", "message": str(exc)}, 2)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or save a file: %s" % exc}, 1)
    return 2


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_brief")
    raise SystemExit(main())
