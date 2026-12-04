"""The application helper's tool (application-helper skill): a source-backed preflight before any watched
e-app work, the case packet, corrections and the e-app plan. Carrier material lives in the one shared
catalog, written with ios_carriers.py (case-tracker's tool) and only read here.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_application.py packet-gaps "<case.json>" [--today 2026-11-22]
    scripts/run scripts/cli/ios_application.py case-start --data-dir "<folder>" --household "<id or name>" \
        --carrier "Example Life" --product-type term [--product-name "Term 20"] [--state PA]
    scripts/run scripts/cli/ios_application.py preflight --data-dir "<folder>" --case-id <id> [--now <ISO>]
    scripts/run scripts/cli/ios_application.py correct --data-dir "<folder>" --case-id <id> --field billing_mode \
        --value monthly --source "Ana on the phone today" [--now <ISO>]
    scripts/run scripts/cli/ios_application.py check-line < <the application check's JSON>
    scripts/run scripts/cli/ios_application.py eapp-plan --data-dir "<folder>" --case-id <id> [--now <ISO>]

JSON is always printed, on one line. `say` holds the lines the reply uses as they are.

packet-gaps: the preflight on a case given as JSON (case, facts, optional "catalog": carrier catalog lines in
  the shared format), with no data folder and nothing written. For tests, golden tasks and plain checks.
preflight: reads the case, the household file and the fact finder (never health notes), and the carrier
  material in scope from the catalog; lists what's missing, what two sources disagree on, and what the
  carrier's cited material doesn't allow; saves the packet (cases/<case_id>-packet.md). Running it again keeps
  every correction and when each open item was first seen. It never says the application is complete for a
  carrier unless reviewed, current material confirms it, and never that a carrier accepted it.
check-line: the one "Blocked:" sentence (every blocking reason in it) from the application check's JSON on
  standard input, for the reply to quote word for word. Empty when the check didn't block.
correct: records the right value the agent gave, with where it came from. Refuses Social Security, bank, ID
  and health details: those go only into the carrier's e-app.
eapp-plan: refused until a preflight on the current facts and a passing application check (compliance-guard)
  are both on file from the last day. Then: what to fill, what stays blank, what the agent enters, and the
  words to stop before. `may_sign_or_submit` is always false.

Exit codes: 0 done (a refusal is still 0, with "result": "refused"), 1 something to fix, 2 bad arguments.
"""

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
for _p in (str(_SCRIPTS), str(_CLI)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from insured_os import application, application_sources as catalog, records  # noqa: E402
from insured_os.households import HouseholdError, NeedsQuestion  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _now(text, folder=None):
    """--now as an aware UTC time; a time with no zone is the agent's own (their profile's time zone)."""
    if not text:
        return datetime.now(timezone.utc)
    zone = records._zone(records.agent_zone_name(folder)) if folder else None
    try:
        dt = records.parse_now(str(text).strip(), zone)
    except ValueError:
        dt = None
    if dt is None:
        raise SystemExit(_fail("--now needs a time like 2026-11-22T10:00:00.", 2))
    return dt


def _fail(msg, code=1):
    print(json.dumps({"result": "error", "say": [msg]}, ensure_ascii=False))
    return code


def _folder(args):
    arg = getattr(args, "data_dir", None) or getattr(args, "data_folder", None)
    if arg:
        p = Path(arg).expanduser().resolve()
        if not p.is_dir():
            raise application.ApplicationError("I can't find that data folder.")
        return p
    import ios_optout  # noqa: E402  the usual folder finder
    try:
        found = ios_optout._find_folder(None)
    except Exception as exc:  # noqa: BLE001
        raise application.ApplicationError(str(exc))
    if found is None:
        raise application.ApplicationError("I can't find your Insured OS folder. Say where it is.")
    return Path(found).resolve()


def _stdin_json():
    text = sys.stdin.read()
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except ValueError:
        raise application.ApplicationError("What came in on standard input isn't readable JSON.")


def _value(text):
    s = str(text)
    if s.strip()[:1] in "[{":
        try:
            return json.loads(s)
        except ValueError:
            pass
    return s


def main(argv=None):
    ap = _Parser(prog="ios_application.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")

    def with_folder(p):
        p.add_argument("--data-dir")
        p.add_argument("--data-folder")
        p.add_argument("--now")
        return p

    sub.add_parser("check-line")
    g = sub.add_parser("packet-gaps")
    g.add_argument("file")
    g.add_argument("--today")
    s = with_folder(sub.add_parser("case-start"))
    s.add_argument("--household", required=True)
    s.add_argument("--carrier", required=True)
    s.add_argument("--product-type", required=True)
    s.add_argument("--product-name", default="")
    s.add_argument("--state", default="")
    s.add_argument("--case-id", default="")
    s.add_argument("--insured-person-id", default="")
    s.add_argument("--policy-id", default="")
    p = with_folder(sub.add_parser("preflight"))
    p.add_argument("--case-id", required=True)
    p.add_argument("--stale-after-days", type=int, default=catalog.DEFAULT_STALE_AFTER_DAYS)
    c = with_folder(sub.add_parser("correct"))
    c.add_argument("--case-id", required=True)
    c.add_argument("--field", required=True)
    c.add_argument("--value", required=True)
    c.add_argument("--source", required=True)
    c.add_argument("--by", default="agent")
    e = with_folder(sub.add_parser("eapp-plan"))
    e.add_argument("--case-id", required=True)

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        out = _run(args)
    except (application.ApplicationError, catalog.CatalogError, HouseholdError) as exc:
        return _fail(str(exc))
    except NeedsQuestion as exc:
        print(json.dumps({"result": "which_one", "say": [str(exc)],
                          "options": [h.get("name") or h.get("slug") for h in getattr(exc, "choices", []) or []]},
                         ensure_ascii=False))
        return 0
    except records.UnreadableFileError as exc:
        return _fail(str(exc))
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


def _run(args):
    if args.cmd == "check-line":
        return application.check_line(_stdin_json())
    if args.cmd == "packet-gaps":
        try:
            data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise application.ApplicationError("I can't read that case file as JSON.")
        today = date.fromisoformat(args.today) if args.today else date.today()
        case = data.get("case") or {k: v for k, v in data.items() if k not in ("facts", "catalog", "corrections")}
        cat = catalog.catalog_from_lines(data.get("catalog") or [])
        srcs = catalog.sources_in(cat, str(case.get("carrier") or ""), str(case.get("product_type") or ""),
                                  str(case.get("product_name") or ""), str(case.get("state") or ""), today)
        return application.preflight(case, data.get("facts") or {}, srcs, data.get("corrections") or {}, {}, today)
    folder = _folder(args)
    now = _now(args.now, folder)
    today = records.agent_today(folder, now)
    if args.cmd == "case-start":
        return application.case_start(folder, args.household, args.carrier, args.product_type, args.product_name,
                                      args.state, args.case_id, today,
                                      args.insured_person_id, args.policy_id)
    if args.cmd == "preflight":
        return application.run_preflight(folder, args.case_id, now, args.stale_after_days)
    if args.cmd == "correct":
        return application.correct(folder, args.case_id, args.field, _value(args.value), args.source, args.by, now)
    if args.cmd == "eapp-plan":
        return application.eapp_plan(folder, args.case_id, now)


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_application")
    sys.exit(main())
