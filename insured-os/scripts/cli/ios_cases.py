"""The case tool (case-tracker skill): pending applications kept current, with every requirement owned and
every piece of news dated by its source, and honest client updates.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_cases.py pending
    scripts/run scripts/cli/ios_cases.py show --case PA-CASE-001
    scripts/run scripts/cli/ios_cases.py days-pending --today 2026-11-15 cases/PA-CASE-001.md
    scripts/run scripts/cli/ios_cases.py next-requirement --case PA-CASE-002
    scripts/run scripts/cli/ios_cases.py status --case PA-CASE-001 --set approved --source carrier_email --as-of 2026-11-14
    scripts/run scripts/cli/ios_cases.py req --case PA-CASE-002 --item aps --status open --owner doctor_office \
        --source carrier_email --as-of 2026-11-16
    scripts/run scripts/cli/ios_cases.py plan-checks --case PA-CASE-002
    scripts/run scripts/cli/ios_cases.py client-update --case PA-CASE-002
    scripts/run scripts/cli/ios_cases.py scan-draft --case PA-CASE-002 <<'EOF'
    Hi Raj, ...
    EOF
    scripts/run scripts/cli/ios_cases.py mark-update --case PA-CASE-002
    scripts/run scripts/cli/ios_cases.py household-status --case PA-CASE-001 --set approved

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> or --today <date> to stand in
for the clock, --dry-run to write nothing. JSON is always printed, on one line.

What holds: news from an older source never replaces newer news (kept_newer); two sources that disagree on
the same day are a conflict left for the agent to settle (--resolve, with the agent as the source); every
open requirement shows its owner or "no owner yet"; stale status shows as stale. The answers never repeat
the private Note column or the Updates lines, and never a policy number. scan-draft is the case check on a
client update, run after humanizer and before compliance-guard, which still runs last. Nothing here sends,
signs, submits or binds anything; plan-checks hands verification steps to follow-up's task list.

Exit codes: 0 done (a refusal with a plain reason is still 0 with "result": "refused"), 1 the folder or a
file can't be read or written, 2 bad arguments.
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

from insured_os import cases, drafts, followups, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args, required=True):
    if args.data_dir:
        p = Path(args.data_dir).expanduser()
        if not paths.looks_like_data_folder(p):
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        if not required:
            return None
        msg = paths.missing_folder_message() or "I can't find your Insured OS data folder."
        raise SystemExit(_emit({"result": "error", "message": msg}, 1))
    return Path(found).resolve()


def build_parser():
    ap = _Parser(prog="ios_cases.py", description="Pending cases: status, requirements, client updates.")
    sub = ap.add_subparsers(dest="cmd")

    def common(p, case=True):
        p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
        p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00)")
        p.add_argument("--today", help="the date to treat as today in your time zone (2026-11-16)")
        p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
        if case:
            p.add_argument("--case", required=True, help="the case id, like PA-CASE-001")
        return p

    common(sub.add_parser("pending", help="every open case: days pending, next requirement, what needs a look"),
           case=False)
    common(sub.add_parser("show", help="one case, safe to show (no private notes)"))
    for name, hlp in (("days-pending", "days since submitted, for an open case"),
                      ("next-requirement", "the open requirement due first")):
        p = common(sub.add_parser(name, help=hlp), case=False)
        p.add_argument("--case", help="the case id")
        p.add_argument("file", nargs="?", help="or a case file's path")
    s = common(sub.add_parser("status", help="record news about the whole case, with its source and date"))
    s.add_argument("--set", required=True, help=", ".join(cases.STATUSES))
    s.add_argument("--source", required=True, help=", ".join(cases.SOURCES))
    s.add_argument("--as-of", default="", help="the date of the email, portal page or call (agent: today)")
    s.add_argument("--summary", default="", help="a few plain words for the case file (no health details)")
    s.add_argument("--resolve", action="store_true", help="the agent settles a disagreement")
    r = common(sub.add_parser("req", help="add a requirement or record news about one"))
    r.add_argument("--item", required=True, help=", ".join(cases.ITEMS))
    r.add_argument("--label", default="", help="a short plain label (needed for other)")
    r.add_argument("--status", default="", help="open, done or waived")
    r.add_argument("--owner", default="", help=", ".join(cases.OWNERS))
    r.add_argument("--due", default="")
    r.add_argument("--next-check", default="")
    r.add_argument("--source", default="agent", help=", ".join(cases.SOURCES))
    r.add_argument("--as-of", default="")
    r.add_argument("--source-ref", default="", help="which email or portal page, or a catalog doc_id (no private "
                                                    "details)")
    r.add_argument("--resolve", action="store_true", help="the agent settles a disagreement")
    pc = common(sub.add_parser("plan-checks", help="hand an owned check for each requirement that needs one to "
                                                   "follow-up's task list"))
    pc.add_argument("--days", type=int, default=2, help="checks due within this many days (default 2)")
    common(sub.add_parser("client-update", help="what an honest update to the client may say"))
    common(sub.add_parser("scan-draft", help="the case check on a client update (words on stdin)"))
    common(sub.add_parser("mark-update", help="note the client got an update today (needs the touch in the log)"))
    hs = common(sub.add_parser("household-status", help="after the agent's yes: the household's policy status line"))
    hs.add_argument("--set", required=True, help=", ".join(cases.POLICY_STATUSES))
    hs.add_argument("--first-premium-paid", action="store_true", help="the agent says the first premium is paid")
    su = common(sub.add_parser("save-update", help="save a checked client update: the case check runs here first, "
                                                   "then follow-up's draft save (words on stdin)"))
    su.add_argument("--to", required=True)
    su.add_argument("--person-id", required=True)
    su.add_argument("--channel", required=True)
    su.add_argument("--subject", default="")
    su.add_argument("--check-result", required=True)
    su.add_argument("--check-ref", required=True)
    su.add_argument("--warnings", default="")
    ss = common(sub.add_parser("set-stale", help="save the agent's own stale window, in days"), case=False)
    ss.add_argument("--days", required=True, type=int)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    try:
        if args.cmd in ("days-pending", "next-requirement") and args.file:
            c = cases.read_case_file(args.file)
            if args.today:
                t = cases.today_for(None, args.today)
            else:
                dd = _folder(args)
                zone = records._zone(records.agent_zone_name(dd))
                t = cases.today_for(dd, None, records.parse_now(args.now, zone) if args.now else None)
        else:
            dd = _folder(args)
            zone = records._zone(records.agent_zone_name(dd))
            now = records.parse_now(args.now, zone) if args.now else None
            t = cases.today_for(dd, args.today, now)
            if now is None and args.today:
                # a run given only a day still dates what it writes from that day (noon there), never the machine
                now = records.parse_now("%sT12:00:00" % t.isoformat(), zone)
            if args.cmd in ("days-pending", "next-requirement"):
                if not args.case:
                    return _emit({"result": "error", "message": "Give --case or a case file."}, 2)
                c = cases.read_case(dd, args.case)
        if args.cmd == "days-pending":
            n = cases.days_pending(c, t)
            return _emit({"result": "ok", "days_pending": n, "today": t.isoformat(),
                          "say": ("%d day%s pending" % (n, "" if n == 1 else "s")) if n is not None
                          else "Not pending: the case is closed or has no submitted date."})
        if args.cmd == "next-requirement":
            r = cases.next_requirement(c)
            if r is None:
                return _emit({"result": "ok", "next": None, "say": "No open requirements on file."})
            folder = args.data_dir if (args.file and args.data_dir) else (None if args.file else dd)
            stale = cases.stale_days(folder) if folder else cases.STALE_DAYS
            v = cases._req_view(r, t, stale, str(c["front"].get("status") or "").lower())
            return _emit({"result": "ok", "next": v, "item": v["item"],
                          "say": "Next: %s (%s%s)." % (v["label"], v["owner_words"],
                                                       (", due %s" % v["due_words"]) if v["due_words"] else "")})
        if args.cmd == "pending":
            return _emit(cases.pending(dd, t))
        if args.cmd == "show":
            s = cases.case_summary(dd, cases.read_case(dd, args.case), t)
            return _emit(dict(s, result="ok"))
        if args.cmd == "status":
            return _emit(cases.record_status(dd, args.case, args.set, args.source, args.as_of, args.summary,
                                             resolve=args.resolve, today=t, dry_run=args.dry_run))
        if args.cmd == "req":
            return _emit(cases.record_requirement(dd, args.case, args.item, status=args.status, source=args.source,
                                                  as_of=args.as_of, owner=args.owner, due=args.due,
                                                  next_check=args.next_check, label_text=args.label,
                                                  resolve=args.resolve, today=t, dry_run=args.dry_run,
                                                  source_ref=args.source_ref))
        if args.cmd == "plan-checks":
            return _emit(cases.plan_checks(dd, args.case, t, horizon_days=args.days, now=now, dry_run=args.dry_run))
        if args.cmd == "client-update":
            return _emit(cases.client_update_plan(dd, args.case, t))
        if args.cmd == "scan-draft":
            return _emit(cases.scan_draft(dd, args.case, sys.stdin.read()))
        if args.cmd == "household-status":
            return _emit(cases.set_household_policy_status(dd, args.case, args.set,
                                                           first_premium_paid=args.first_premium_paid,
                                                           dry_run=args.dry_run))
        if args.cmd == "save-update":
            return _emit(cases.save_update(dd, args.case, sys.stdin.read(), args.to, args.person_id, args.channel,
                                           args.check_result, args.check_ref, subject=args.subject,
                                           warnings=[w.strip() for w in args.warnings.split(",") if w.strip()],
                                           now=now, dry_run=args.dry_run))
        if args.cmd == "set-stale":
            return _emit(cases.set_stale_days(dd, args.days, dry_run=args.dry_run))
        if args.cmd == "mark-update":
            return _emit(cases.mark_client_update(dd, args.case, t, dry_run=args.dry_run))
    except (cases.CaseError, followups.FollowUpError, drafts.DraftError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except ValueError as exc:
        return _emit({"result": "error", "message": str(exc)}, 2)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or save a file: %s" % exc}, 1)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
