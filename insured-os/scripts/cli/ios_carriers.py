"""The shared carrier reference catalog (insured_os/carriers.py), used by case-tracker and application-helper
now and maintained by the carrier-library skill later.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_carriers.py list --carrier "Fictional Mutual Life"
    scripts/run scripts/cli/ios_carriers.py add --carrier "Fictional Mutual Life" --doc-type billing_rules \
        --title "Term billing guide" --version 2026.2 --effective 2026-07-01 --file carriers/fml-billing-2026-2.pdf \
        --reviewed-by "Jordan Ellis" --reviewed-on 2026-11-10 --facts '{"billing_modes": ["annual", "monthly_eft"]}'
    scripts/run scripts/cli/ios_carriers.py lookup --carrier "Fictional Mutual Life" --product term --key billing_modes
    scripts/run scripts/cli/ios_carriers.py check --carrier "Fictional Mutual Life" --product term \
        --key billing_modes --value quarterly
    scripts/run scripts/cli/ios_carriers.py review --doc-id CS-1a2b3c4d5e --by "Jordan Ellis" --on 2026-11-16
    scripts/run scripts/cli/ios_carriers.py supersede --old CS-... --new CS-...
    scripts/run scripts/cli/ios_carriers.py conflicts

Common options: --data-dir (else Insured OS finds the folder), --today <date>, --dry-run. JSON on one line.

lookup and check only ever answer from current, reviewed material on file: found / supported / unsupported
with the cited source, conflict (a question for a person, never a winner), unverified (only stale,
unreviewed, expired or replaced material), or missing (nothing on file; never a guess).

Exit codes: 0 done (a refusal is 0 with "result": "refused"), 1 the folder can't be read or written,
2 bad arguments.
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.dont_write_bytecode = True

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import carriers, followups, paths, records  # noqa: E402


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
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        raise SystemExit(_emit({"result": "error", "message": paths.missing_folder_message()
                                or "I can't find your Insured OS data folder."}, 1))
    return Path(found).resolve()


def _preview(args, res):
    """Without --confirmed nothing was written: say so, so the skill asks for the okay first."""
    if args.confirmed or res.get("result") not in ("added", "updated"):
        return res
    out = dict(res, result="preview", written=0, would=res.get("result"))
    out["say"] = ("Nothing saved yet. %sAsk the agent for the okay, then run the same command with --confirmed."
                  % (("It would save: " + res["preview"] + " ") if res.get("preview") else ""))
    return out


def build_parser():
    ap = _Parser(prog="ios_carriers.py", description="The carrier reference catalog.")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--data-dir")
        p.add_argument("--today", help="the date to treat as today (2026-11-16)")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--confirmed", action="store_true",
                       help="the agent said okay to this exact change; without it, add, correct, review and "
                            "supersede only show what they would save")
        p.add_argument("--review-days", type=int, default=carriers.REVIEW_DAYS,
                       help="reviewed longer ago than this counts as stale (default %d)" % carriers.REVIEW_DAYS)
        return p

    def scope(p, key=True):
        p.add_argument("--carrier", required=True)
        p.add_argument("--product", default="")
        p.add_argument("--state", default="")
        p.add_argument("--product-name", default="", help="the plan's own name, like Term 20 (optional)")
        if key:
            p.add_argument("--key", required=True, help="the fact, like billing_modes")
        p.add_argument("--use", default="", help="only material allowed for this use: " + ", ".join(carriers.USES))
        return p

    ls = common(sub.add_parser("list", help="documents on file with their freshness"))
    ls.add_argument("--carrier", default="")
    ls.add_argument("--product", default="")
    ls.add_argument("--state", default="")
    ls.add_argument("--doc-type", default="")
    ls.add_argument("--use", default="")
    ls.add_argument("--product-name", default="")
    a = common(sub.add_parser("add", help="add one authorized document (the same one twice is one item)"))
    a.add_argument("--carrier", required=True)
    a.add_argument("--doc-type", required=True, help=", ".join(carriers.DOC_TYPES))
    a.add_argument("--source", default="", help="the carrier's web address, or where the file came from")
    a.add_argument("--file", default="", help="the file inside the data folder (its fingerprint is taken)")
    a.add_argument("--sha256", default="")
    a.add_argument("--title", default="")
    a.add_argument("--version", default="")
    a.add_argument("--product", default="")
    a.add_argument("--product-name", default="", help="the plan's own name, like Term 20 (optional)")
    a.add_argument("--next-check", default="", help="the day to look at it again (stale after that)")
    a.add_argument("--states", default="", help="two-letter codes, comma separated (blank: every state)")
    a.add_argument("--effective", default="")
    a.add_argument("--retrieved", default="")
    a.add_argument("--reviewed-by", default="")
    a.add_argument("--reviewed-on", default="")
    a.add_argument("--expires", default="")
    a.add_argument("--use", default="reference", help=", ".join(carriers.USES) + " (comma separated)")
    a.add_argument("--facts", default="", help="JSON, only what the document itself says")
    a.add_argument("--note", default="")
    rv = common(sub.add_parser("review", help="record who reviewed a document and when"))
    rv.add_argument("--doc-id", required=True)
    rv.add_argument("--by", required=True)
    rv.add_argument("--on", required=True)
    rs = common(sub.add_parser("restore", help="undo a replacement or withdrawal: the document is active again"))
    rs.add_argument("--doc-id", required=True)
    co = common(sub.add_parser("correct", help="a corrected reading of a document already on file"))
    co.add_argument("--doc-id", required=True)
    co.add_argument("--facts", required=True, help="JSON, only what the document itself says")
    co.add_argument("--reviewed-by", default="")
    co.add_argument("--reviewed-on", default="")
    sp = common(sub.add_parser("supersede", help="mark an older version replaced by a newer one"))
    sp.add_argument("--old", required=True)
    sp.add_argument("--new", required=True)
    scope(common(sub.add_parser("lookup", help="what the current material says about one fact")))
    ck = scope(common(sub.add_parser("check", help="is this value allowed by the current material?")))
    ck.add_argument("--value", required=True)
    common(sub.add_parser("conflicts", help="active versions of the same document that disagree"))
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    dd = _folder(args)
    writes = ("add", "correct", "review", "supersede", "restore")
    if args.cmd in writes and not args.confirmed:
        args.dry_run = True  # the tool holds every catalog change until the agent's okay
    try:
        today = carriers._day(args.today) if args.today else records.agent_today(dd)
        if today is None:
            return _emit({"result": "error", "message": "--today has to be a date like 2026-11-16."}, 2)
        rd = args.review_days
        if args.cmd == "list":
            cat = carriers.read_catalog(dd)
            items = carriers.sources_for(dd, args.carrier, args.product, args.state, args.doc_type, today, rd,
                                         use=args.use, product_name=args.product_name) \
                if args.carrier else [carriers._cite(e, today, rd, cat) for e in cat.values()]
            out = {"result": "ok", "documents": items, "count": len(items)}
            torn = carriers.torn_lines(dd)
            if torn:
                out["torn_lines"] = torn
                out["say"] = ("%d save%s to your carrier list was cut off and is skipped; nothing in it is used."
                              % (torn, "" if torn == 1 else "s"))
            return _emit(out)
        if args.cmd == "add":
            return _emit(_preview(args, carriers.add_source(
                dd, args.carrier, args.doc_type, args.source, title=args.title, version=args.version,
                product=args.product, states=args.states, effective_date=args.effective,
                retrieved_date=args.retrieved, sha256=args.sha256, file=args.file, reviewed_by=args.reviewed_by,
                reviewed_on=args.reviewed_on, expires_on=args.expires,
                permitted_use=[u for u in args.use.split(",") if u.strip()], facts=args.facts, note=args.note,
                dry_run=args.dry_run, product_name=args.product_name, next_check=args.next_check)))
        if args.cmd == "review":
            return _emit(_preview(args, carriers.record_review(dd, args.doc_id, args.by, args.on,
                                                             dry_run=args.dry_run)))
        if args.cmd == "restore":
            return _emit(_preview(args, carriers.restore(dd, args.doc_id, dry_run=args.dry_run)))
        if args.cmd == "correct":
            return _emit(_preview(args, carriers.correct_facts(dd, args.doc_id, args.facts,
                                                             reviewed_by=args.reviewed_by,
                                                             reviewed_on=args.reviewed_on, dry_run=args.dry_run)))
        if args.cmd == "supersede":
            return _emit(_preview(args, carriers.supersede(dd, args.old, args.new, dry_run=args.dry_run)))
        if args.cmd == "lookup":
            return _emit(carriers.lookup_fact(dd, args.carrier, args.key, args.product, args.state, today, rd,
                                              use=args.use, product_name=args.product_name))
        if args.cmd == "check":
            return _emit(carriers.check_value(dd, args.carrier, args.key, args.value, args.product, args.state,
                                              today, rd, use=args.use, product_name=args.product_name))
        if args.cmd == "conflicts":
            items = carriers.version_conflicts(dd, today, rd)
            return _emit({"result": "ok", "conflicts": items, "count": len(items)})
    except (carriers.CatalogError, followups.FollowUpError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except Exception as exc:  # noqa: BLE001  never a bare traceback: the caller always gets JSON
        return _emit({"result": "error", "message": "The carrier list tool hit a problem it didn't expect (%s). "
                                                    "Nothing was changed by this command." % type(exc).__name__}, 1)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or save a file: %s" % exc}, 1)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
