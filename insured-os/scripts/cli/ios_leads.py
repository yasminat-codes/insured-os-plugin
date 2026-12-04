"""The lead engine's tool (lead-engine skill): bring leads in with source, cost and consent proof,
keep the source list, and read the numbers back.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_leads.py import "<vendor.csv>" --data-folder "<folder>" --source "LeadCo"
    scripts/run scripts/cli/ios_leads.py import "<vendor.csv>" --data-folder "<folder>" --total-cost 250 --write
    scripts/run scripts/cli/ios_leads.py add --data-folder "<folder>" --first Dana --last Lee \
        --phone 215-555-0101 --state PA --source "Facebook" --cost 0 --write
    scripts/run scripts/cli/ios_leads.py scorecard --data-folder "<folder>"
    scripts/run scripts/cli/ios_leads.py revive --data-folder "<folder>" --channel sms --from 2024-01-01 --to 2024-12-31
    scripts/run scripts/cli/ios_leads.py sources --data-folder "<folder>"
    scripts/run scripts/cli/ios_leads.py source-add --data-folder "<folder>" --name "LeadCo" --type aged --cost-per-lead 2.50
    scripts/run scripts/cli/ios_leads.py score --data-folder "<folder>"
--data-dir works the same as --data-folder. Without either, Insured OS finds the folder.
JSON is always printed, on one line.

import (and add, for one lead the agent gives in chat):
  Reads the file with setup's importer (any CSV, .xlsx, .vcf, or rows as JSON with --rows-json), so the
  same rules hold: private columns are dropped, notes are scrubbed, date_in only from a real inquiry or
  form date, and the opt-out screen runs on every row (stops in the file or already on file). Then:
  - source: the file's source column, else --source. A lead with no source isn't written.
  - cost: the file's cost column, else --cost (each), else --total-cost split across the rows to the
    cent, else the source's cost_per_lead in leads/sources.csv. A lead with no cost isn't written
    (--cost 0 for free leads).
  - consent: "yes" only when the row gives a consent date, a consent source and a wording id, and that
    wording is on rules/consent-wording.md, was in use by that date and fits that source. Anything less
    is unknown (consent_missing), and those leads get no automated texts or calls.
  - duplicates: rows already on file (any lead list, household or CRM file) or repeated in the file
    are counted and skipped unless --keep-duplicates.
  Setup's book import (setup Step 7) writes its lead rows with this same command, so a file gives the
  same answer whichever skill brings it in. For an .xlsx, a .vcf, JSON rows or a CSV with a title line,
  --save-csv saves a plain CSV the opt-out command can read (screen.save_csv_first says when).
  Nothing is written without --write, and --write comes only after the agent saw the counts and said
  yes. With --write: rows go into leads/open-leads.csv (setup's append_leads), proven consent is
  recorded one channel at a time with the same writer as ios_consent.py --grant (a "granted" line in
  logs/consent-log.csv), and a new source is added to leads/sources.csv. Nothing is ever sent.

scorecard: per source and in total, cost per lead, contact rate, appointment rate, cost per app and
  cost per sale. Contacted counts a lead status that shows they were reached or an outgoing touch in the
  touch log; a sale is status issued or a linked client household with an issued policy. A rate the files
  can't speak to (every lead still new, nothing logged) is unknown, never 0%. A source with any lead
  missing a cost shows no cost figures. --source, --from and --to (on date_in) narrow it.

revive: the aged leads a revival message may go to on --channel (sms by default): written consent on
  record for that channel and no stop that reaches it. Window: --from/--to on date_in, or
  --older-than-days. Everyone else is listed with the reason; "by_hand" lists the ones the agent can
  still call themselves (each call still goes through the compliance check). "say_in_reply" is the
  line the reply carries word for word whenever anyone is left out for consent or offered a call by
  hand; "check_inputs" is what each revival draft is checked with (purpose marketing, send_via of the
  route the reply recommends).

score: a simple 0 to 100 score for open leads, with the reasons.

Exit codes: 0 done, 1 something to fix (file can't be read, no folder, a write failed), 2 bad arguments.
"""

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
for _p in (str(_SCRIPTS), str(_CLI)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from insured_os import importer, leads, records  # noqa: E402
from insured_os.compliance import rules as _rules  # noqa: E402
import ios_import  # noqa: E402  (setup's opt-out screen and write decisions, reused as they are)

BadArgs = ios_import.BadArgs
Problem = ios_import.Problem


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _day(text, flag):
    if not text:
        return None
    s = str(text).strip()
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        raise BadArgs("%s needs a date like 2026-11-16." % flag)


def _folder(args, need):
    arg = args.data_folder or args.data_dir
    folder = ios_import._find_folder(arg, need)
    return Path(folder).resolve() if folder is not None else None


# ---------------------------------------------------------------- import and add


def _name(rec):
    return leads.display_name(rec)


def _block_missing(recs):
    """Rows that would be written but have no source or no cost: blocked, with the reason."""
    for rec in recs:
        if rec.get("write") != "ready":
            continue
        need = []
        if not str(rec.get("source") or "").strip():
            need.append("where the lead came from (--source)")
        if not str(rec.get("cost") or "").strip():
            need.append("what the lead cost (--cost, --total-cost, or 0 for a free lead)")
        if need:
            rec["write"], rec["write_note"] = "blocked", "needs " + " and ".join(need)


NEW_WORDING_ROW_LINE = (
    "For a vendor's consent to count, the wording their form showed goes on your consent wording list as a new row, "
    "with its own wording id, the date it went into use and where it's used (the vendor's page), after your attorney "
    "reads it. An old row never changes, so a vendor's page is never added to a row that's already there. Ask the "
    "vendor for the actual form or a screenshot as proof.")

STOP_STATUSES = leads.STOP_SCREEN_STATUSES


def _held_by_stop(rec):
    """A row whose file gives consent proof but who asked to stop (or may have). The stop comes first: none of
    their consent is counted or recorded, and they're never described as having consent (iteration 3, eval 8)."""
    return (rec.get("consent_proof") or {}).get("status") == "yes" and leads.asked_to_stop(rec)


_CHANNEL_WORDS = {"all": "all contact", "sms": "texts", "call": "calls", "email": "email", "whatsapp": "WhatsApp"}


def _stop_channels(rec):
    """The channels this person asked to stop, from the file's stop columns, the stops on file and the notes."""
    scr = rec.get("screen") or {}
    out = []
    for ch in list(scr.get("file_says") or []) + list(scr.get("stop_channels") or []) + list(scr.get("note_channels") or []):
        if ch not in out:
            out.append(ch)
    return ["all"] if "all" in out else out


def _stop_words(chans):
    names = [_CHANNEL_WORDS.get(c, c) for c in chans] or ["all contact"]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _show_stop_only(rec, proof):
    """A row whose person asked to stop (or may have) shows no consent at all: not "proven", no consent
    channels, no consent date, source or wording. It shows only that they asked to stop, and on which channel,
    in plain words that never repeat the vendor's column name ("SMS Opt-In Withdrawn") or call it an opt-in
    that was withdrawn (iteration 4, eval 8)."""
    scr = rec.get("screen") or {}
    possible = scr.get("status") == "unclear" and not scr.get("file_says") and not scr.get("stop_channels")
    chans = _stop_channels(rec)
    words = _stop_words(chans)
    rec["consent"] = "possible_stop" if possible else "asked_to_stop"
    rec.pop("consent_channels", None)
    rec["consent_sms"], rec["consent_call"] = "no", "no"
    rec["asked_to_stop_on"] = [] if possible else chans
    rec["consent_proof"] = {"status": "stop", "channels": [], "declined": proof.get("declined") or [],
                            "date": None, "source": None, "wording_ref": None,
                            "code": "possible_stop" if possible else "asked_to_stop"}
    # The one sentence the skill says a stop with (SKILL.md Step 3): "<Name> asked to stop <channel>."
    if possible:
        rec["stop_line"] = "%s may have asked to stop." % _name(rec)
    else:
        rec["stop_line"] = "%s asked to stop %s." % (_name(rec), words)
    for w in rec.get("warnings") or []:
        if w.get("code") == "stop_on_file":
            w["message"] = "They asked to stop %s. That stop is already on file, so they come in with consent no." % words
        elif w.get("code") == "stop_needs_recording":
            w["message"] = ("They asked to stop %s. Record that stop first with the opt-out tool; I won't add them "
                            "until it's on file." % words)


def _summary(recs):
    real = [r for r in recs if not any(w["code"] == "empty_row" for w in r["warnings"])]
    missing = leads.flag_missing_consent(recs)
    dups = leads.dedupe(recs)
    held = [r for r in real if _held_by_stop(r)]
    asked = [r for r in held if (r.get("screen") or {}).get("status") != "unclear"]
    return {"rows": len(recs),
            "consent_proven": sum(1 for r in real if (r.get("consent_proof") or {}).get("status") == "yes") - len(held),
            "asked_to_stop": len(asked),
            "possible_stop": len(held) - len(asked),
            "consent_missing": len(missing),
            "duplicate": len(dups),
            "duplicate_on_file": sum(1 for d in dups if d["how"] == "duplicate_on_file"),
            "duplicate_in_file": sum(1 for d in dups if d["how"] == "duplicate_in_file"),
            "cost_missing": sum(1 for r in real if not str(r.get("cost") or "").strip()),
            "source_missing": sum(1 for r in real if not str(r.get("source") or "").strip()),
            "not_licensed_state": sum(1 for r in real if any(w["code"] == "not_licensed_state" for w in r["warnings"])),
            "every_lead_has_source_and_cost": all(str(r.get("source") or "").strip() and str(r.get("cost") or "").strip()
                                                  for r in real)}


def _message(out, summary, wrote):
    c = out["counts"]
    parts = ["Read %d lead%s from %s." % (summary["rows"], "" if summary["rows"] == 1 else "s", out["file"])]
    if out["columns"]["dropped"]:
        parts.append("Left out %s (private, never stored)." % ", ".join(d["column"] for d in out["columns"]["dropped"]))
    parts.append("%d with consent proof on record, %d without." % (summary["consent_proven"], summary["consent_missing"]))
    if summary["consent_missing"]:
        parts.append("No automated texts or calls to the %d without; a call you dial yourself still goes through the "
                     "compliance check (Do Not Call, hours, call limits)." % summary["consent_missing"])
    if {m.get("reason") for m in out.get("consent_missing") or []} & {"consent_source_mismatch",
                                                                       "consent_wording_not_listed"}:
        parts.append(NEW_WORDING_ROW_LINE)
    if summary["asked_to_stop"]:
        n = summary["asked_to_stop"]
        parts.append("%d asked to stop, so %s no outreach on the channel%s they stopped, and no consent is recorded "
                     "for %s." % (n, "they get" if n != 1 else "this person gets", "s" if n != 1 else "",
                                  "them" if n != 1 else "this person"))
        who = [r["stop_line"] for r in out.get("rows") or [] if r.get("consent") == "asked_to_stop"]
        if who:
            parts.append(" ".join(who))
    if summary["possible_stop"]:
        parts.append("%d may have asked to stop, so no consent is recorded for %s until the agent says what that "
                     "means." % (summary["possible_stop"], "them" if summary["possible_stop"] != 1 else "this person"))
    if summary["duplicate"]:
        parts.append("%d duplicate%s (%d already on file, %d repeated in the file)." % (
            summary["duplicate"], "" if summary["duplicate"] == 1 else "s", summary["duplicate_on_file"],
            summary["duplicate_in_file"]))
    if summary["source_missing"]:
        parts.append("%d with no source." % summary["source_missing"])
    if summary["not_licensed_state"]:
        parts.append("%d live in a state you're not licensed in: they come in as leads, but you can't quote, sell or "
                     "advise there." % summary["not_licensed_state"])
    if summary["cost_missing"]:
        parts.append("%d with no cost." % summary["cost_missing"])
    scr = out.get("screen") or {}
    if scr.get("needs_stop_recorded"):
        parts.append("%d asked not to be contacted and that isn't recorded yet: record those stops first, then run "
                     "this again." % scr["needs_stop_recorded"])
    if scr.get("stopped_on_file"):
        parts.append("%d already have a stop on file." % scr["stopped_on_file"])
    if scr.get("unclear"):
        parts.append("%d have a possible stop the agent needs to explain." % scr["unclear"])
    if wrote is None:
        parts.append("%d ready to add, %d blocked, %d skipped. Nothing was written and nothing was sent."
                     % (c["ready"], c["blocked"], c["skipped"]))
    else:
        parts.append("Added %d to leads/open-leads.csv; consent recorded for %d. Nothing was sent."
                     % (len(wrote), len({x["lead_id"] for x in out.get("consent_recorded") or []})))
    return " ".join(parts)


def run_import(args, table=None):
    if args.only_rows and args.skip_rows:
        raise BadArgs("Use --only-rows or --skip-rows, not both.")
    only = ios_import._row_set(args.only_rows) if args.only_rows else None
    skip = ios_import._row_set(args.skip_rows) if args.skip_rows else set()
    notes_cleared = ios_import._row_set(args.notes_not_stops) if args.notes_not_stops else set()
    overrides = ios_import._column_overrides(args.column)
    flags = ios_import._flag_overrides(args.map)
    today = _day(args.today, "--today")
    if args.channel not in records.OPT_OUT_CHANNELS:
        raise BadArgs("--channel must be one of: %s." % ", ".join(records.OPT_OUT_CHANNELS))
    data_dir = _folder(args, need=bool(args.write))
    if table is None:
        src_file = args.file or args.file_pos
        if bool(src_file) == bool(args.rows_json):
            raise BadArgs("Give the lead file (a .csv, .xlsx or .vcf), or the rows Claude read with --rows-json.")
        try:
            if src_file:
                table = importer.read_table(src_file)
            else:
                if args.rows_json == "-":
                    text, label = sys.stdin.read(), "rows-json"
                else:
                    p = Path(args.rows_json).expanduser()
                    if not p.is_file():
                        raise Problem("There's no file at %s." % p)
                    text, label = p.read_text(encoding="utf-8-sig"), p.name
                table = importer.read_rows_json(text, label)
        except importer.ImportProblem as exc:
            raise Problem(str(exc))
    missing = [c for c in list(overrides) + list(flags) if c.lower() not in {h.lower() for h in table.header}]
    if missing:
        raise BadArgs("The file has no column called %s. Its columns are: %s." % (", ".join(missing),
                                                                                ", ".join(table.header)))
    numbers = [n for n, _r in table.rows]
    if len(set(numbers)) != len(numbers):
        raise Problem("Two rows in this list have the same row number, so I can't tell them apart safely.")
    try:
        li = leads.import_csv(table=table, data_dir=data_dir, source=args.source, cost=args.cost,
                              total_cost=args.total_cost, column_overrides=overrides, flag_overrides=flags,
                              today=today)
    except ValueError as exc:
        raise BadArgs(str(exc))
    if li.on_file.problem and data_dir is not None:
        raise Problem("I couldn't read your records to check for people already on file. %s" % li.on_file.problem)
    recs = li.recs
    out = {"ok": True, "mode": "write" if args.write else "preview", "format": table.format,
           "file": table.source_file, "data_dir": str(data_dir) if data_dir else ""}
    screen = {"ran": False}
    if data_dir is not None:
        try:
            counts = ios_import.screen_rows(data_dir, table, li.mapping, recs, args.channel, li.on_file, notes_cleared)
        except records.UnreadableFileError as exc:
            raise Problem("I couldn't read the opt-out logs, so I can't screen this list. %s %s" % (exc.reason, exc.fix))
        screen = {"ran": True, "stop_columns": dict(li.mapping.flags), "channel": args.channel}
        screen.update(counts)
        if counts.get("flag_stops_to_record"):
            # The same rule as setup's ios_import.py: the opt-out tool reads a plain CSV with the column names on
            # line 1, so anything else is saved as a CSV first (--save-csv, private columns and notes left out).
            direct = (table.format == "csv" and (args.file or args.file_pos) and not table.title_lines
                      and not table.extra_columns)
            if direct:
                target = str(Path(args.file or args.file_pos).expanduser().resolve())
            elif args.save_csv:
                target = str(Path(args.save_csv).expanduser().resolve())
            else:
                target = "<a CSV in the data folder>"
            screen["save_csv_first"] = not direct and not args.save_csv
            commands = ios_import._optout_commands(data_dir, li.mapping, target, args.channel)
            screen["optout_commands"] = commands
            screen["optout_command"] = " && ".join(commands)
        note_cmds = [{"row": r["row"], "name": _name(r), "words": r["screen"].get("note_says", ""),
                      "channels": r["screen"].get("note_channels", []), "command": r["screen"]["record_command"]}
                     for r in recs if (r.get("screen") or {}).get("record_command")]
        if note_cmds:
            screen["note_stop_commands"] = note_cmds
        dnc_cmds = [{"row": r["row"], "name": _name(r), "command": r["screen"]["dnc_command"]}
                    for r in recs if (r.get("screen") or {}).get("dnc_command")]
        if dnc_cmds:
            screen["dnc_commands"] = dnc_cmds
    if getattr(args, "save_csv", None):
        out["saved_csv"] = str(ios_import.save_csv(table, li.mapping, args.save_csv))
    out["screen"] = screen
    ios_import.decide(recs, only, skip, args.keep_duplicates)
    _block_missing(recs)
    summary = _summary(recs)
    out["summary"] = summary
    wrote = None
    if args.write:
        ready = [r for r in recs if r["write"] == "ready"]
        try:
            result = leads.write_import(data_dir, ready, li.on_file.ids, now=args.now)
        except records.UnreadableFileError as exc:
            raise Problem("I couldn't read leads/open-leads.csv, so nothing was added. %s %s" % (exc.reason, exc.fix))
        except OSError as exc:
            raise Problem("I couldn't save leads/open-leads.csv (%s), so nothing was added. If it's open in Excel, "
                          "close it and try again." % exc.__class__.__name__)
        for rec in ready:
            rec["write"] = "written"
        wrote = [{"row": r["row"], "lead_id": r.get("lead_id", ""), "name": _name(r)} for r in ready]
        out["written"] = wrote
        out["consent_recorded"] = result["consent_recorded"]
        out["consent_not_recorded"] = result["consent_not_recorded"]
        out["sources_added"] = result["sources_added"]
        out["stops_linked"] = result["stops_linked"]
        out["not_written"] = [{"row": r["row"], "name": _name(r), "why": r["write_note"]}
                              for r in recs if r["write"] in ("blocked", "skip")]
        if wrote:
            out["next"] = ("Copy the new leads to the CRM (upsert_contact). Their first messages are follow-up's job, "
                           "drafted for the agent to approve; nothing goes out on its own.")
    warn_counts = {}
    for r in recs:
        for w in r["warnings"]:
            warn_counts[w["code"]] = warn_counts.get(w["code"], 0) + 1
    out["counts"] = {"rows": len(recs), "ready": sum(1 for r in recs if r["write"] in ("ready", "written")),
                     "blocked": sum(1 for r in recs if r["write"] == "blocked"),
                     "skipped": sum(1 for r in recs if r["write"] == "skip"), "warnings": warn_counts}
    out["consent_missing"] = leads.flag_missing_consent(recs)
    out["duplicates"] = leads.dedupe(recs)
    out["columns"] = li.mapping.to_dict()
    out["columns"]["lead_engine"] = {"cost": li.lead_cols["cost"],
                                     "consent": [c for c, _ch in li.lead_cols["consent"]],
                                     "consent_date": li.lead_cols["consent_date"],
                                     "consent_source": li.lead_cols["consent_source"],
                                     "consent_wording_ref": li.lead_cols["consent_wording_ref"]}
    for rec in recs:
        proof = rec.get("consent_proof") or {}
        if leads.asked_to_stop(rec):
            _show_stop_only(rec, proof)
            continue
        rec["consent_proof"] = {k: proof.get(k) for k in ("status", "channels", "declined", "date", "source", "wording_ref", "code")}
    out["rows"] = recs
    out["notes"] = list(table.notes) + li.notes
    out["message"] = _message(out, summary, wrote)
    return out


def run_add(args):
    name_given = args.first or args.last or args.name
    if not (name_given and (args.phone or args.email)):
        raise BadArgs("A new lead needs a name and a phone or email.")
    row = {"First Name": args.first or "", "Last Name": args.last or "", "Name": args.name or "",
           "Phone": args.phone or "", "Email": args.email or "", "State": args.state or "",
           "Product": args.product or "", "Lead Source": args.source or "", "Inquiry Date": args.date_in or "",
           "Notes": args.notes or ""}
    overrides = {"First Name": "first_name", "Last Name": "last_name", "Name": "name", "Phone": "phone",
                 "Email": "email", "State": "state", "Product": "product_interest", "Lead Source": "source",
                 "Inquiry Date": "date_in", "Notes": "notes"}
    if args.consent:
        if args.consent != "yes":
            raise BadArgs("--consent only takes yes (leave it out when they didn't agree in writing).")
        chans = [c.strip().lower() for c in (args.consent_channels or "sms,call").split(",") if c.strip()]
        bad = [c for c in chans if c not in ("sms", "call")]
        if bad:
            raise BadArgs("--consent-channels takes sms and call (a lead's email consent is recorded with "
                          "ios_consent.py --grant email).")
        for c in chans:
            row["%s Consent" % ("SMS" if c == "sms" else "Call")] = "yes"
        row["Consent Date"] = args.consent_date or ""
        row["Consent Source"] = args.consent_source or ""
        row["Consent Wording ID"] = args.consent_wording_ref or ""
    table = importer.read_rows_json(json.dumps({"source_file": "the lead you gave", "rows": [row]}), "the lead you gave")
    args.column = ["%s=%s" % (k, v) for k, v in overrides.items()]
    args.map = []
    args.only_rows = args.skip_rows = args.notes_not_stops = None
    args.keep_duplicates = args.keep_duplicate
    args.channel = "all"
    args.total_cost = None
    args.file = args.file_pos = args.rows_json = None
    args.save_csv = None
    return run_import(args, table=table)


# ---------------------------------------------------------------- sources, scorecard, revive, score


def run_sources(args):
    data_dir = _folder(args, need=True)
    rows = leads.read_sources(data_dir)
    counts = {}
    for lead in leads.all_leads(data_dir):
        k = leads.source_key(lead.get("source")) or "(no source)"
        counts[k] = counts.get(k, 0) + 1
    out_rows = []
    listed = set()
    for r in rows:
        k = leads.source_key(r.get("name"))
        listed.add(k)
        listed.add(leads.source_key(r.get("source_id")))
        out_rows.append(dict(r, leads=counts.get(k, 0) + (counts.get(leads.source_key(r.get("source_id")), 0)
                                                          if leads.source_key(r.get("source_id")) != k else 0)))
    unlisted = sorted(k for k in counts if k not in listed)
    msg = "%d source%s on your list." % (len(rows), "" if len(rows) == 1 else "s")
    if unlisted:
        msg += " Leads name %d source%s that aren't on it yet: %s." % (len(unlisted), "" if len(unlisted) == 1 else "s",
                                                                     ", ".join(unlisted))
    return {"ok": True, "sources": out_rows, "not_on_list": unlisted, "message": msg}


def run_source_add(args):
    data_dir = _folder(args, need=True)
    try:
        res = leads.add_source(data_dir, args.name, args.type, args.cost_per_lead, args.vendor_contact,
                               args.consent_proof, args.notes, dry_run=args.dry_run)
    except ValueError as exc:
        raise BadArgs(str(exc))
    msg = ("%s %s to leads/sources.csv." % ("Would add" if args.dry_run else "Added", res["row"]["name"])
           if res["added"] else "%s is already on your source list; nothing changed." % res["row"].get("name"))
    return {"ok": True, "added": res["added"], "dry_run": bool(args.dry_run), "source": res["row"], "message": msg}


def _pct(text):
    return (text.rstrip("0").rstrip(".") if "." in text else text) + "%" if text else "n/a"


def _rates_text(r):
    """The contact and appointment part of a scorecard line. An unknown rate is said as unknown, never 0%."""
    unknown = r.get("unknown") or []
    if "contact_rate" in unknown:
        return ("contacts and appointments unknown (every lead still says new and no call or text to them is "
                "logged)")
    if "appointment_rate" in unknown:
        return "%s contacted (from your touch log), appointments unknown (no lead status past new)" % (
            _pct(r["contact_rate_pct"]))
    return "%s contacted, %s set an appointment" % (_pct(r["contact_rate_pct"]), _pct(r["appointment_rate_pct"]))


def _sales_text(r):
    if r.get("sales") is None:
        return "sales unknown"
    return "%d sale%s%s" % (r["sales"], "" if r["sales"] == 1 else "s",
                            (", $%s a sale" % r["cost_per_sale"]) if r["cost_per_sale"] else "")


def run_scorecard(args):
    data_dir = _folder(args, need=True)
    card = leads.scorecard(data_dir, source=args.source, date_from=_day(args.date_from, "--from"),
                           date_to=_day(args.date_to, "--to"))
    lines = []
    unknown_sales = []
    for r in card["sources"]:
        if r["leads"] == 0:
            continue
        bits = ["%s: %d lead%s" % (r["source"], r["leads"], "" if r["leads"] == 1 else "s")]
        if r["spend"]:
            bits.append("$%s spent, $%s a lead" % (r["spend"], r["cost_per_lead"]))
        else:
            bits.append("%d with no cost, so no cost figures" % r["no_cost"])
        bits.append(_rates_text(r))
        bits.append(_sales_text(r))
        if r.get("sales") is None:
            unknown_sales.append(r["source"])
        lines.append(", ".join(bits) + ".")
    t = card["total"]
    if not lines:
        lines.append("No leads to count yet.")
    else:
        bits = ["All together: %d lead%s" % (t["leads"], "" if t["leads"] == 1 else "s")]
        if t["spend"]:
            bits.append("$%s spent, $%s a lead" % (t["spend"], t["cost_per_lead"]))
        else:
            bits.append("%d with no cost, so no total cost figures" % t["no_cost"])
        if t.get("sales") is not None:
            bits.append(_sales_text(t))
        elif len(unknown_sales) == len(lines):
            bits.append("sales unknown")
        else:
            n = t.get("sales_known_sources") or 0
            bits.append("at least %d sale%s (sales unknown for %s)" % (n, "" if n == 1 else "s",
                                                                       ", ".join(unknown_sales)))
        lines.append(", ".join(bits) + ".")
    leaders = []
    for key, words in (("contact_rate", "contact rate"), ("appointment_rate", "appointment rate")):
        lead = (card.get("leaders") or {}).get(key)
        if lead:
            names = lead["sources"]
            who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            leaders.append("%s %s the best %s (%s)." % (who, "has" if len(names) == 1 else "share", words,
                                                       _pct(lead["rate_pct"])))
    # Said beside the scorecard, never folded into the message (which ends with the "All together" line).
    card["say_leaders"] = " ".join(leaders)
    card.update({"ok": True, "message": " ".join(lines)})
    return card


def run_revive(args):
    data_dir = _folder(args, need=True)
    if args.older_than_days is not None and args.older_than_days < 0:
        raise BadArgs("--older-than-days can't be below zero.")
    try:
        res = leads.revive_select(data_dir, channel=args.channel, date_from=_day(args.date_from, "--from"),
                                  date_to=_day(args.date_to, "--to"), older_than_days=args.older_than_days,
                                  source=args.source, today=_day(args.today, "--today"))
    except ValueError as exc:
        raise BadArgs(str(exc))
    reasons = {}
    for e in res["not_selected"]:
        reasons[e["code"]] = reasons.get(e["code"], 0) + 1
    res["counts"] = {"selected": len(res["selected"]), "not_selected": len(res["not_selected"]),
                     "by_hand": len(res["by_hand"]), "dnc_likely_blocked": len(res["dnc_likely_blocked"]),
                     "reasons": reasons}
    word = {"sms": "texts", "call": "automated calls", "email": "email", "whatsapp": "WhatsApp"}[res["channel"]]
    msg = ("%d lead%s can get revival %s (written consent on record, no stop). %d can't." %
           (len(res["selected"]), "" if len(res["selected"]) == 1 else "s", word, len(res["not_selected"])))
    if res["by_hand"]:
        msg += (" %d of those could still get a call you dial yourself (a call, never a text or email), each through "
                "the compliance check first." % len(res["by_hand"]))
    if res["dnc_likely_blocked"]:
        msg += (" %d more are on a Do Not Call registry with no recent inquiry, so the check will likely stop calls to "
                "them too." % len(res["dnc_likely_blocked"]))
    for line in res["say_in_reply"]:
        msg += " " + line
    msg += " Nothing was sent."
    res.update({"ok": True, "message": msg})
    return res


def run_score(args):
    data_dir = _folder(args, need=True)
    states = _rules.licensed_states(str(data_dir)) or []
    scored = leads.score_leads(data_dir, today=_day(args.today, "--today"), licensed_states=states)
    return {"ok": True, "leads": scored, "points": leads.SCORE_POINTS,
            "message": "%d open lead%s scored." % (len(scored), "" if len(scored) == 1 else "s")}


# ---------------------------------------------------------------- main


def _common(p):
    p.add_argument("--data-folder", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--data-dir", help="the same as --data-folder")
    p.add_argument("--json", action="store_true", help="print JSON (always on)")


def _import_args(p):
    p.add_argument("--source", help="the lead source for rows with no source column")
    p.add_argument("--cost", help="what each lead cost, for rows with no cost column (0 for free)")
    p.add_argument("--write", action="store_true", help="add the confirmed rows to leads/open-leads.csv")
    p.add_argument("--today", help="the date to treat as today (2026-11-16), for tests")
    p.add_argument("--now", help="the time to treat as now, for tests")


def build_parser():
    parser = _Parser(description="Bring leads in with source, cost and consent proof; read the numbers back.")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("import", help="read a lead file and, with --write, add the confirmed rows")
    _common(p)
    _import_args(p)
    p.add_argument("file_pos", nargs="?", help="the lead file: a .csv, .xlsx or .vcf")
    p.add_argument("--file", help="the same as the file argument")
    p.add_argument("--rows-json", help="rows Claude read from a screenshot or PDF, as JSON (a file, or - for stdin)")
    p.add_argument("--total-cost", help="what the whole file cost; split across its rows to the cent")
    p.add_argument("--column", action="append", default=[], metavar="COLUMN=FIELD", help="say what a column holds")
    p.add_argument("--map", action="append", default=[], metavar="COLUMN=FIELD", help="a stop column for the screen")
    p.add_argument("--channel", default="all", help="what a plain stop column stops (default all)")
    p.add_argument("--only-rows", help="with --write: only these row numbers (2,5-9)")
    p.add_argument("--skip-rows", help="with --write: every ready row but these")
    p.add_argument("--keep-duplicates", action="store_true", help="with --write: add rows already on file too")
    p.add_argument("--notes-not-stops", metavar="ROWS", help="rows whose notes the agent says aren't a stop")
    p.add_argument("--save-csv", help="also save the rows as a CSV (private columns and notes left out) for the "
                                      "opt-out tool, the same as setup's ios_import.py --save-csv")
    p = sub.add_parser("add", help="one new lead the agent gives in chat")
    _common(p)
    _import_args(p)
    for flag in ("--first", "--last", "--name", "--phone", "--email", "--state", "--product", "--date-in", "--notes",
                 "--consent-channels", "--consent-date", "--consent-source", "--consent-wording-ref"):
        p.add_argument(flag)
    p.add_argument("--consent", help="yes, only with a consent date, source and wording id")
    p.add_argument("--keep-duplicate", action="store_true", help="add them even if they're already on file")
    p = sub.add_parser("sources", help="the source list with lead counts")
    _common(p)
    p = sub.add_parser("source-add", help="add a source to leads/sources.csv")
    _common(p)
    p.add_argument("--name", required=True)
    p.add_argument("--type", default="", help=", ".join(leads.SOURCE_TYPES))
    p.add_argument("--cost-per-lead")
    p.add_argument("--vendor-contact", default="")
    p.add_argument("--consent-proof", default="", help="yes or no: does this source give consent proof")
    p.add_argument("--notes", default="")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("scorecard", help="cost per lead, rates and cost per sale by source")
    _common(p)
    p.add_argument("--source")
    p.add_argument("--from", dest="date_from")
    p.add_argument("--to", dest="date_to")
    p = sub.add_parser("revive", help="which aged leads a revival message may go to")
    _common(p)
    p.add_argument("--channel", default="sms", help="sms (default), call, email or whatsapp")
    p.add_argument("--from", dest="date_from")
    p.add_argument("--to", dest="date_to")
    p.add_argument("--older-than-days", type=int)
    p.add_argument("--source")
    p.add_argument("--today")
    p = sub.add_parser("score", help="a simple score for open leads")
    _common(p)
    p.add_argument("--today")
    return parser


RUNNERS = {"import": run_import, "add": run_add, "sources": run_sources, "source-add": run_source_add,
           "scorecard": run_scorecard, "revive": run_revive, "score": run_score}


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        out = RUNNERS[args.cmd](args)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except Problem as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    except records.UnreadableFileError as exc:
        print(json.dumps({"ok": False, "error": "%s %s" % (exc.reason, exc.fix)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


def _quiet_main() -> int:
    try:
        code = main()
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        return 0


if __name__ == "__main__":
    sys.exit(_quiet_main())
