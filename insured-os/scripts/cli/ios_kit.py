"""The welcome tool (welcome skill, Insured Welcome): the new family checklist, its stage, the early service
actions after approval, and the family's checklist page.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_kit.py start --household johnson
    scripts/run scripts/cli/ios_kit.py stage --household johnson
    scripts/run scripts/cli/ios_kit.py status --household johnson
    scripts/run scripts/cli/ios_kit.py set-dates --household johnson --delivery-date 2026-11-24 --source "agent said"
    scripts/run scripts/cli/ios_kit.py plan --household johnson
    scripts/run scripts/cli/ios_kit.py done --household johnson --item c_delivery_meeting --ref "agent said: delivered"
    scripts/run scripts/cli/ios_kit.py skip --household johnson --item d_referral --reason "agent chose not to"
    scripts/run scripts/cli/ios_kit.py scheduled --household johnson --item d_edu_1 --receipt "job 42" --tool "GoHighLevel"
    scripts/run scripts/cli/ios_kit.py facts --household johnson
    scripts/run scripts/cli/ios_kit.py channel --household johnson --item d_edu_1
    scripts/run scripts/cli/ios_kit.py render-page clients/johnson --stdout
    scripts/run scripts/cli/ios_kit.py scan --household johnson < letter.txt
    scripts/run scripts/cli/ios_kit.py education-schedule --start 2026-11-15
    scripts/run scripts/cli/ios_kit.py owners

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> and --today <date> to stand in
for the clock, --dry-run to write nothing. JSON is printed on one line (education-schedule prints the dates).

What it writes: clients/<slug>/kit-checklist.md, the household's kit_status line, tasks in tasks.csv through
follow-up's task tool (one task list), and a "schedule" line in logs/operations.jsonl only with a scheduler's
own receipt. It never sends, books or schedules anything, never records a stop or consent, and never says a
payment was missed: with no carrier payment feed, a draft date makes a check to do.

Exit codes: 0 done (a refusal with a plain reason is still 0 with "result": "refused"), 1 the folder or a file
can't be read or written, 2 bad arguments.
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

from insured_os import followups, households, kit, migrate, operations, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args) -> Path:
    if getattr(args, "data_dir", None):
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


def _common(p, household=True):
    p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
    p.add_argument("--today", help="the date to treat as today in your time zone (2026-11-16)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    if household:
        p.add_argument("--household", required=True, help="the household: folder name, id, family or member name")
        p.add_argument("--policy-id", default="", help="which policy, when the household has more than one")


def build_parser():
    ap = _Parser(description="Insured Welcome: the new family checklist, its stage and early service actions.")
    sub = ap.add_subparsers(dest="cmd")
    for name, helptext in (("start", "make the family's checklist (once) and set its stage"),
                           ("stage", "which stage the family is in, from the checklist and the records"),
                           ("status", "where a family is: stage, counts, next item, its service tasks"),
                           ("plan", "plan the delivery and first-service actions after approval"),
                           ("facts", "the policy facts that can be shared (never the policy number)")):
        _common(sub.add_parser(name, help=helptext))
    p = sub.add_parser("set-dates", help="record the delivery day or the first draft day")
    _common(p)
    p.add_argument("--delivery-date", default="")
    p.add_argument("--first-draft-date", default="")
    p.add_argument("--source", default="", help="where the date came from (\"agent said\", \"carrier portal\")")
    for name in ("done", "skip"):
        p = sub.add_parser(name, help="tick an item with what happened" if name == "done" else
                           "skip an item with why (cancelled, never counted as done)")
        _common(p)
        p.add_argument("--item", required=True, help="the checklist item key (ios_kit.py status lists them)")
        p.add_argument("--ref" if name == "done" else "--reason", required=True,
                       dest="note", help="what happened" if name == "done" else "why it's skipped")
    p = sub.add_parser("channel", help="before drafting a message: the channel it can use, or the blocked line")
    _common(p)
    p.add_argument("--item", default="", help="the message (d_edu_1..d_edu_5, d_referral, welcome_note)")
    p.add_argument("--prefer", default="", help="sms or email, when the agent asked for one")
    p = sub.add_parser("scheduled", help="note that a scheduler really holds a message, with its receipt")
    _common(p)
    p.add_argument("--item", required=True)
    p.add_argument("--receipt", default="", help="the scheduler's own id or receipt")
    p.add_argument("--tool", default="", help="the scheduler's name")
    p.add_argument("--template-id", default="", help="the approved template it uses word for word, if any "
                                                     "(only then can it send on its own)")
    p = sub.add_parser("render-page", help="the family's private checklist page (no uploads, nothing sensitive)")
    p.add_argument("household_dir", help="the household folder (clients/<slug>)")
    p.add_argument("--policy-id", default="", help="which policy, when the household has more than one")
    p.add_argument("--stage", default="")
    p.add_argument("--today", default=None)
    p.add_argument("--stdout", action="store_true", help="print the page itself instead of JSON")
    p.add_argument("--out", default="", help="write the page to this file (inside the data folder)")
    p = sub.add_parser("scan", help="scan text on standard input for anything that can't be shared")
    p.add_argument("--data-dir")
    p.add_argument("--household", default="")
    p = sub.add_parser("education-schedule", help="the five education-message dates over 60 days")
    p.add_argument("--start", required=True, help="the delivery day (YYYY-MM-DD)")
    p.add_argument("--json", action="store_true")
    sub.add_parser("owners", help="who owns each early service action: welcome or client-care")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        if args.cmd == "owners":
            return _emit({"result": "ok", "owners": kit.OWNERS, "purposes": kit.ACTION_PURPOSE,
                          "source_event_format": "service:<purpose>:<policy_id>:<period>"})
        if args.cmd == "education-schedule":
            days = kit.education_schedule(args.start)
            if args.json:
                return _emit({"result": "ok", "dates": [d.isoformat() for d in days],
                              "words": [kit._words(d) for d in days]})
            sys.stdout.write(", ".join(d.isoformat() for d in days) + "\n")
            return 0
        if args.cmd == "render-page":
            res = kit.render_page(args.household_dir, stage=args.stage, today=args.today, policy_id=args.policy_id)
            if res["result"] != "ok":
                return _emit(res)
            if args.out:
                out = Path(args.out).expanduser().resolve()
                home = Path(args.household_dir).expanduser().resolve()
                if paths.is_inside_plugin(out) or home not in out.parents:
                    return _emit({"result": "refused", "message": "The page goes in the family's own folder in "
                                                                  "your data folder (clients/<family>/), nowhere "
                                                                  "else."})
                paths.write_text_safely(out, res["html"])
            if args.stdout:
                sys.stdout.write(res["html"])
                return 0
            res = dict(res)
            res.pop("html", None)
            res["written"] = bool(args.out)
            return _emit(res)
        if args.cmd == "scan":
            text = sys.stdin.read()
            hh = None
            if args.household:
                data_dir = _folder(args)
                hh = households.load_household(kit.household_dir(data_dir, args.household))
            hits = kit.scan_for_sensitive_data(text, hh)
            return _emit({"result": "clear" if not hits else "found", "hits": hits})
        data_dir = _folder(args)
        now = _now(args, data_dir)
        common = dict(today=args.today, now=now)
        if args.cmd == "start":
            return _emit(kit.start(data_dir, args.household, args.policy_id, dry_run=args.dry_run, **common))
        if args.cmd == "stage":
            hh_dir = kit.household_dir(data_dir, args.household)
            if args.policy_id and not kit.has_welcome(data_dir, hh_dir, args.policy_id):
                return _emit({"result": "no_kit", "stage": "no_kit", "policy_id": args.policy_id,
                              "message": "Welcome never started for this policy (no checklist, no welcome task)."})
            return _emit(kit.stage_of(data_dir, args.household, args.policy_id, **common))
        if args.cmd == "status":
            return _emit(kit.status(data_dir, args.household, args.policy_id, **common))
        if args.cmd == "plan":
            return _emit(kit.plan(data_dir, args.household, args.policy_id, dry_run=args.dry_run, **common))
        if args.cmd == "channel":
            return _emit(kit.message_channel(data_dir, args.household, args.item, args.policy_id, args.prefer))
        if args.cmd == "facts":
            return _emit(kit.shareable_facts(data_dir, args.household, args.policy_id))
        if args.cmd == "set-dates":
            return _emit(kit.set_dates(data_dir, args.household, args.delivery_date, args.first_draft_date,
                                       args.source, dry_run=args.dry_run, policy_id=args.policy_id, **common))
        if args.cmd in ("done", "skip"):
            return _emit(kit.mark(data_dir, args.household, args.item, "done" if args.cmd == "done" else "skipped",
                                  args.note, args.policy_id, dry_run=args.dry_run, **common))
        if args.cmd == "scheduled":
            return _emit(kit.record_scheduled(data_dir, args.household, args.item, args.receipt, args.tool,
                                              args.policy_id, template_id=args.template_id, now=now,
                                              dry_run=args.dry_run))
    except households.NeedsQuestion as exc:
        return _emit({"result": "which_household", "message": str(exc),
                      "matches": getattr(exc, "choices", [])})
    except (kit.KitError, followups.FollowUpError, operations.JournalError, migrate.MigrationError,
            households.HouseholdError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except ValueError as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or write a file: %s" % exc}, 1)
    return _emit({"result": "error", "message": "Unknown command."}, 2)


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_kit")
    raise SystemExit(main())
