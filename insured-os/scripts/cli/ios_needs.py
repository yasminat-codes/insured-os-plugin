"""The needs analysis tool (needs-analysis skill): the coverage estimate, the fact finder record and the
preflight before an application.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_needs.py dime --income 60000 --years 10 --debts 20000 --mortgage 180000 \
        --education 50000 --existing 100000
    scripts/run scripts/cli/ios_needs.py dime --household alvarez --data-dir "<folder>"
    scripts/run scripts/cli/ios_needs.py record --household alvarez --source "call with the client, 2026-11-22" \
        --data-dir "<folder>" [--status confirmed|reported] [--correct annual_income,mortgage] [--dry-run] <<'EOF'
    {"annual_income": 60000, "income_years": 10, "existing_coverage": "yes"}
    EOF
    scripts/run scripts/cli/ios_needs.py show --household alvarez --data-dir "<folder>"
    scripts/run scripts/cli/ios_needs.py preflight --household alvarez --data-dir "<folder>" [--now ISO]
    scripts/run scripts/cli/ios_needs.py facts

dime: a DIME-style coverage estimate (debts + income x years + mortgage + education + final expenses, less
  existing coverage). Always labeled an estimate, never a quote; "missing_inputs" lists the parts not given.
  With --household it reads the fact finder (disputed facts are left out and named).
record: merges facts (JSON object on standard input) into clients/<household>/fact-finder.md. All or nothing.
  A different value from one on file is kept as disputed (both values and sources) unless --correct names it.
  --dry-run shows the plan and writes nothing; the skill saves only after the agent's okay. Health answers,
  policy, Social Security, bank and ID numbers are refused.
show: the fact finder as JSON (for the agent only; it's a private record).
  Each run returns "plan_say": one plain line per planned change (labels, never fact keys) for the reply.
  --person-id must be one of the household's people. A fact already in dispute takes only a --correct.
preflight: what the application still needs from the fact finder (missing and disputed facts, each with who
  fixes it), the application gates as a dry run, and the lines the reply must carry. Read-only.
  --product names the product the agent mentioned when the fact finder has none yet (an annuity then needs
  the best-interest worksheet).
screen: is there a health detail or a private number in some words (standard input)? Never echoes them; a
  health detail is called only "the health note" in the reply.
facts: the fact names this tool keeps, with their labels.

JSON is always printed, on one line. Exit codes: 0 done (look at "result"), 1 something to fix, 2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
for _p in (str(_SCRIPTS), str(_CLI)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from insured_os import needs, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args):
    if args.data_dir:
        p = Path(args.data_dir).expanduser()
        if not paths.looks_like_data_folder(p):
            raise needs.NeedsError("That folder isn't an Insured OS data folder (no settings.json).")
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        raise needs.NeedsError(paths.missing_folder_message() or "I can't find your Insured OS data folder.")
    return Path(found).resolve()


def _now(args, data_dir):
    if not getattr(args, "now", None):
        return None
    zone = records._zone(records.agent_zone_name(data_dir))
    try:
        return records.parse_now(args.now, zone)
    except ValueError as exc:
        raise needs.NeedsError(str(exc))


def main(argv=None):
    p = _Parser(description="Needs analysis: coverage estimate, fact finder and preflight.")
    sub = p.add_subparsers(dest="cmd")

    d = sub.add_parser("dime")
    for flag in ("income", "years", "debts", "mortgage", "education", "final-expenses", "existing"):
        d.add_argument("--" + flag)
    d.add_argument("--household")
    d.add_argument("--data-dir")
    d.add_argument("--now")

    r = sub.add_parser("record")
    r.add_argument("--household", required=True)
    r.add_argument("--source", required=True)
    r.add_argument("--status", default="confirmed", choices=needs.STATUSES)
    r.add_argument("--correct", default="")
    r.add_argument("--person-id", default="")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--facts-json", help="the facts as JSON (else standard input)")
    r.add_argument("--data-dir")
    r.add_argument("--now")

    s = sub.add_parser("show")
    s.add_argument("--household", required=True)
    s.add_argument("--data-dir")

    f = sub.add_parser("preflight")
    f.add_argument("--household", required=True)
    f.add_argument("--data-dir")
    f.add_argument("--now")
    f.add_argument("--product", default="", help="the product the agent named, when the fact finder has none yet")

    sc = sub.add_parser("screen")
    sc.add_argument("--text", help="the words to screen (else standard input)")

    sub.add_parser("facts")

    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return 2
    try:
        if args.cmd == "screen":
            return _emit(needs.screen(args.text if args.text is not None else sys.stdin.read()))
        if args.cmd == "facts":
            return _emit({"result": "ok", "facts": [{"key": k, "label": v[0], "kind": v[1], "owner": v[2]}
                                                    for k, v in needs.FACTS.items()]})
        if args.cmd == "dime":
            if args.household:
                if any(getattr(args, f) not in (None, "") for f in ("income", "years", "debts", "mortgage",
                                                                       "education", "final_expenses", "existing")):
                    raise needs.NeedsError("Use either --household (it reads their fact finder) or the numbers, "
                                           "not both.")
                return _emit(needs.dime_from_record(_folder(args), args.household, now=_now(args, _folder(args))))
            return _emit(needs.dime_estimate(args.income, args.years, args.debts, args.mortgage, args.education,
                                             args.final_expenses, args.existing))
        data_dir = _folder(args)
        if args.cmd == "record":
            raw = args.facts_json if args.facts_json is not None else sys.stdin.read()
            try:
                facts = json.loads(raw or "{}")
            except ValueError:
                raise needs.NeedsError("The facts need to be a JSON object, like {\"annual_income\": 60000}.")
            corrections = [c.strip() for c in args.correct.split(",") if c.strip()]
            out = needs.record_facts(data_dir, args.household, facts, args.source, status=args.status,
                                     corrections=corrections, person_id=args.person_id,
                                     now=_now(args, data_dir), dry_run=args.dry_run)
            return _emit(out, 0 if out.get("result") != "refused" else 1)
        if args.cmd == "show":
            return _emit(needs.show(data_dir, args.household))
        if args.cmd == "preflight":
            return _emit(needs.preflight(data_dir, args.household, now=_now(args, data_dir), product=args.product))
    except needs.NeedsError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except (ValueError, OverflowError) as exc:  # last guard: JSON always comes out, never a traceback
        return _emit({"result": "error", "message": "I couldn't read one of the values (%s). Check the numbers "
                                                    "and dates and try again." % exc}, 1)
    return 2


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_needs")
    raise SystemExit(main())
