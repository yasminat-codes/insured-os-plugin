"""The client care tool (client-care skill): birthdays, reviews, conversions, payment checks and concerns,
chargeback exposure (an estimate), a bounded observed money view and the family protection summary.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_care.py birthdays --from 2026-11-15 --days 7
    scripts/run scripts/cli/ios_care.py conversion-radar --today 2026-11-15
    scripts/run scripts/cli/ios_care.py chargeback-at-risk --today 2026-11-15
    scripts/run scripts/cli/ios_care.py payments --today 2026-11-15
    scripts/run scripts/cli/ios_care.py plan --today 2026-11-15 [--days 14] [--write]
    scripts/run scripts/cli/ios_care.py brief --today 2026-11-15
    scripts/run scripts/cli/ios_care.py economics --from 2026-01-01 --to 2026-11-15
    scripts/run scripts/cli/ios_care.py report --household rivera --today 2026-11-15 [--save]
    scripts/run scripts/cli/ios_care.py event-add --kind payment_failed --policy-id pol-rivera-1 \
        --date 2026-11-15 --source agent_reported
    scripts/run scripts/cli/ios_care.py events
    scripts/run scripts/cli/ios_care.py template-add --purpose birthday --channel sms --person-id p-ana \
        --check-ref "<check_ref>" --check-result pass --agent-approved <<'EOF'
    Happy birthday, {first_name}! ...
    EOF

The data folder is --data-dir, or a folder given last on the line (golden tasks do that), or the one Insured
OS finds. --now and --today stand in for the clock. JSON is always printed, on one line.

What it writes: care/service-events.csv (event-add, add-only), tasks.csv through follow-up's task writer
(plan --write, replay-safe), a family summary in the household's folder (report --save), and one row in
rules/approved-templates.md (template-add, only after a passed check and the agent's yes). It never sends,
books or schedules anything, and it never records a stop or consent.

Exit codes: 0 done (a refusal with a plain reason is still 0 with "result": "refused"), 1 the folder or a file
can't be read, 2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import care, followups, households, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args) -> Path:
    given = args.data_dir or getattr(args, "folder", None)
    if given:
        p = Path(given).expanduser()
        if not paths.looks_like_data_folder(p):
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        msg = paths.missing_folder_message() or "I can't find your Insured OS data folder."
        raise SystemExit(_emit({"result": "error", "message": msg}, 1))
    return Path(found).resolve()


def _common(p):
    p.add_argument("folder", nargs="?", help="the data folder (same as --data-dir)")
    p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
    p.add_argument("--today", help="the date to treat as today in your time zone (2026-11-16)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")


def build_parser():
    ap = _Parser(description="Client care: birthdays, reviews, conversions, payment checks, chargeback "
                             "estimates, observed money and the family summary.")
    sub = ap.add_subparsers(dest="cmd")
    b = sub.add_parser("birthdays", help="birthdays in a window and how each person can be reached")
    _common(b)
    b.add_argument("--from", dest="start", help="first day (default today)")
    b.add_argument("--days", type=int, default=7)
    c = sub.add_parser("conversion-radar", help="term policies with a conversion deadline inside the window")
    _common(c)
    c.add_argument("--months", type=int, default=12)
    k = sub.add_parser("chargeback-at-risk", help="advance commission still inside its chargeback period "
                                                  "(an estimate)")
    _common(k)
    pw = sub.add_parser("payments", help="reported payment concerns and policies that need a payment check")
    _common(pw)
    pl = sub.add_parser("plan", help="the care actions due in a window; --write adds the new ones as tasks")
    _common(pl)
    pl.add_argument("--days", type=int, default=14)
    pl.add_argument("--write", action="store_true")
    br = sub.add_parser("brief", help="what the morning brief shows from client care")
    _common(br)
    ec = sub.add_parser("economics", help="observed spend, submissions, issued, paid evidence and chargebacks")
    _common(ec)
    ec.add_argument("--from", dest="start")
    ec.add_argument("--to", dest="end")
    rp = sub.add_parser("report", help="the family protection summary for one household")
    _common(rp)
    rp.add_argument("--household", required=True)
    rp.add_argument("--save", action="store_true")
    ea = sub.add_parser("event-add", help="record a payment, lapse, money or life event")
    _common(ea)
    ea.add_argument("--kind", required=True, help=", ".join(care.EVENT_KINDS))
    ea.add_argument("--date", required=True, help="the day it happened")
    ea.add_argument("--source", required=True, help=", ".join(care.SOURCES))
    ea.add_argument("--policy-id", default="")
    ea.add_argument("--person-id", default="")
    ea.add_argument("--source-ref", default="", help="the statement or notice it came from")
    ea.add_argument("--amount", default="")
    ea.add_argument("--note", default="")
    vo = sub.add_parser("event-void", help="cancel an event recorded by mistake (the file stays add-only)")
    _common(vo)
    vo.add_argument("--event-id", required=True)
    vo.add_argument("--reason", required=True)
    ev = sub.add_parser("events", help="the events on file")
    _common(ev)
    ta = sub.add_parser("template-add", help="save checked words as an approved reminder template (words on "
                                             "stdin, with {first_name})")
    _common(ta)
    ta.add_argument("--purpose", required=True, help="birthday, review_due or payment_date")
    ta.add_argument("--channel", required=True)
    ta.add_argument("--person-id", required=True, help="the person the check was run for")
    ta.add_argument("--check-ref", required=True)
    ta.add_argument("--check-result", required=True)
    ta.add_argument("--template-id", default="")
    ta.add_argument("--agent-approved", action="store_true", help="the agent said yes to it as a template")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    data_dir = _folder(args)
    zone = records._zone(records.agent_zone_name(data_dir))
    now = None
    if args.now:
        try:
            now = records.parse_now(args.now, zone)
        except ValueError as exc:
            return _emit({"result": "error", "message": str(exc)}, 2)
    today = followups.today_for(data_dir, args.today, now)
    try:
        if args.cmd == "birthdays":
            return _emit(care.birthdays_between(data_dir, args.start or today, args.days, now=now))
        if args.cmd == "conversion-radar":
            return _emit(care.conversion_radar(data_dir, today, args.months))
        if args.cmd == "chargeback-at-risk":
            return _emit(care.chargeback_at_risk(data_dir, today))
        if args.cmd == "payments":
            return _emit(care.payment_watch(data_dir, today))
        if args.cmd == "plan":
            plan = care.service_plan(data_dir, today, args.days, now=now)
            if args.write:
                plan["written"] = care.write_plan(data_dir, plan, now=now, dry_run=args.dry_run)
            return _emit(plan)
        if args.cmd == "brief":
            return _emit(care.brief(data_dir, today, now=now))
        if args.cmd == "economics":
            return _emit(care.economics(data_dir, args.start, args.end, today=today))
        if args.cmd == "report":
            rep = care.family_report(data_dir, args.household, today)
            if args.save:
                rep["saved"] = care.save_report(data_dir, rep, dry_run=args.dry_run)
            return _emit(rep)
        if args.cmd == "event-add":
            return _emit(care.add_event(data_dir, args.kind, args.date, args.source, policy_id=args.policy_id,
                                        person_id=args.person_id, source_ref=args.source_ref, amount=args.amount,
                                        note=args.note, now=now, dry_run=args.dry_run))
        if args.cmd == "event-void":
            return _emit(care.void_event(data_dir, args.event_id, args.reason, now=now, dry_run=args.dry_run))
        if args.cmd == "events":
            rows = care.read_events(data_dir)
            return _emit({"result": "ok", "events": rows, "count": len(rows)})
        if args.cmd == "template-add":
            text = sys.stdin.read()
            return _emit(care.add_template(data_dir, text, args.purpose, args.channel, args.person_id,
                                           args.check_ref, args.check_result, args.agent_approved,
                                           template_id=args.template_id, today=today, now=now,
                                           dry_run=args.dry_run))
    except households.NeedsQuestion as exc:
        return _emit({"result": "needs_question", "message": str(exc), "choices": exc.choices})
    except (care.CareError, households.HouseholdError, followups.FollowUpError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or save a file: %s" % exc}, 1)
    return 2


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_care")
    raise SystemExit(main())
