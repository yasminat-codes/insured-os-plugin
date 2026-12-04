"""Bring an agent's book into Insured OS from any common file (setup Step 7, decision D29).

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_import.py --data-dir "<folder>" --file "<book.csv>"
    scripts/run scripts/cli/ios_import.py --data-dir "<folder>" --file contacts.vcf --screen-optouts
    scripts/run scripts/cli/ios_import.py --data-dir "<folder>" --file book.xlsx --write --skip-rows 7,12
    scripts/run scripts/cli/ios_import.py --data-dir "<folder>" --rows-json rows.json
    ... --rows-json -            (the rows on stdin)

What it reads (standard library only):
  .csv            any common header names: First Name, Last Name, Last, Name, Phone, Mobile, Cell,
                  Email, State, Notes, Product, Source, plus an inquiry or form date
  .xlsx           the first sheet (shared strings, inline strings, date cells), no Excel needed
  .vcf            phone contacts, vCard 2.1, 3.0 and 4.0: FN, N, TEL (every number, mobile first),
                  EMAIL, ADR region (the state), folded lines, quoted-printable, many contacts
  --rows-json     rows Claude read off a screenshot, a photo of a contact list or a PDF from an old
                  CRM. This tool does NOT read pictures or PDFs: Claude reads them, shows the agent the
                  rows, and passes them here so they get exactly the same normalizing, warnings and
                  write rules. The JSON is a list of objects (any column names, the same ones a CSV
                  would have), or {"source_file": "screenshot.png", "rows": [...]}. A value may be a
                  list (two phone numbers). An object may carry "row" (its number). When numbers
                  repeat (page 1 row 1, page 2 row 1), the rows are numbered 1 to N in the order given
                  and each record keeps "given_row"; a note says so.
  Column names may sit below a title line or two (CSV and .xlsx): the first row with two or more
  known column names is the header, and the lines above it are skipped (a note says so). Values past
  the last column name get a column of their own ("Column 7"); those rows are blocked
  (wider_than_header) until the agent says what it holds with --column or --map.

What it prints (always JSON):
  {"ok", "mode": "preview" | "write", "format": "csv" | "xlsx" | "vcf" | "rows-json", "file", "sheet",
   "data_dir", "columns": {"used": {column: field}, "stop_columns": {column: field},
                           "dropped": [{"column", "why"}], "ignored": [...], "consent_columns": [...],
                           "date_in_column": "", "dates_not_used": [...]},
   "counts": {"rows", "ready", "blocked", "skipped", "warnings": {code: n}},
   "screen": {"ran", "stop_columns", "needs_stop_recorded", "stopped_on_file", "unclear",
              "optout_command", "save_csv_first"},
   "rows": [ {"row", "source_file", "first_name", "last_name", "phones": ["215-555-0101"],
              "emails": ["ana@example.com"], "state": "PA", "date_in": "", "date_in_column": "",
              "product_interest", "source", "notes", "consent_sms": "", "consent_call": "",
              "consent": "unknown", "dnc_status": "", "company" (only when the file has one),
              "warnings": [{"code", "message", ...}],
              "screen": {"status": "clear" | "needs_stop_recorded" | "stopped_on_file" | "unclear",
                         "file_says": [channels], "why": "", "on_file": {...} | null,
                         "stop_channels": [channels], "dnc_status": "",
                         "note_says", "note_channels", "record_command", "dnc_command"}  (when screened),
              "write": "ready" | "blocked" | "skip", "write_note": "",
              "lead_id": "" (set after --write) } ],
   "written": [{"row", "lead_id", "name"}], "not_written": [{"row", "name", "why"}],   (with --write)
   "notes": [plain words about the whole file], "message": plain words}
Warning codes: no_state, duplicate_on_file, duplicate_in_file, same_name_on_file, looks_like_business,
no_phone_or_email, no_name, empty_row, phone_unreadable, email_unreadable, date_in_unreadable,
date_in_future, stop_needs_recording, stop_on_file, stop_unclear, status_unclear, note_mentions_stop,
notes_private_dropped, dnc_differs_on_file, wider_than_header, cut_off.

The rules (docs/07-compliance.md, setup Step 7):
  - Nothing is written without --write, and --write comes only after the agent has seen the rows
    and said yes. Use --only-rows or --skip-rows (row numbers, "2,5-9") for what they confirmed.
  - Consent is never assumed: consent fields are blank (unknown) whatever the file says. Consent
    with proof comes over afterwards, one channel at a time, with ios_consent.py --grant.
  - date_in is blank unless a column is clearly an inquiry or form date ("Inquiry Date", "Form
    Submitted", "Date In", "Request Date", ...); the JSON says which column was used. "Created",
    "Date Added" and other dates a tool stamps are never used. If the agent says another column
    is the inquiry date, pass --column "Lead Date=date_in". The import date is never used.
  - Dates of birth, Social Security, policy, bank, ID and health columns are dropped: never
    stored and never printed (vCard BDAY too, and vCard NOTE, which is only read for a stop).
  - Notes are scrubbed before they're shown or written: a piece of a note that holds a health
    detail, an SSN, a policy or ID number, a date of birth or bank details is left out, and the
    notes_private_dropped warning names only the kind.
  - The opt-out screen (--screen-optouts; --write always runs it) uses the same code as setup's
    screen (ios_optout.py): the same stop columns and values, and the same check of the logs. A row
    whose file says stop, with no matching stop in the logs yet, is "needs_stop_recorded": --write
    never writes it. Record the stops first with the "optout_command" the JSON gives (for an .xlsx,
    .vcf, JSON rows or a CSV with a title line, save a CSV first with --save-csv), then run this
    again. Every path and column name in a command is quoted for sh. A row whose stop is
    already on file is written with consent "no" for the channels stopped (and status opted_out for
    a stop on every channel), the same way ios_optout.py changes a lead. A stop value the screen
    can't read in a stop column blocks the row until the agent says what it means (map it with
    --map "Column=dnd" or --map "Status=status:dead - do not contact", or --map "Column=ignore").
    A texts-only stop column ("SMS Opt Out", "Do Not Text"; field sms_opt_out) stops texts only:
    its opt-out run uses --channel sms. A Do Not Call registry value (national, state) isn't a stop;
    for someone already on file whose record doesn't show it, the row gets a dnc_differs_on_file
    warning with the exact ios_consent.py --dnc command (it's never dropped quietly).
  - Stops written in words (Notes, tags, a vCard NOTE) are read with the stop-word reader
    ios_optout.py --said uses. A plain stop is needs_stop_recorded and a possible one unclear: the
    row is never written until the stop is on file (screen.record_command, a dry run per channel)
    or the agent says the notes aren't a stop (--notes-not-stops 7,12). The warning quotes only the
    stop words, never the note. Rows are screened by their place in the file, never by row number.
  - --write adds the rows to leads/open-leads.csv with fresh ids in the folder's own pattern
    (PA-L-003 -> PA-L-004; L-0001 in an empty folder), in one whole-file safe write, holding the
    same lock every other writer of that file takes (paths.file_lock).
    Duplicates of someone on file, and repeats inside the file, are skipped unless
    --keep-duplicates. Extra phone numbers go in the phone cell as "215-555-0101 / 610-555-0102" so
    every number matches the person.
  - Setup Step 7 previews and screens a file here, then writes its lead rows with ios_leads.py import
    (this importer and screen, plus each lead's cost and any consent the row fully proves), so a file
    gives the same answer through setup and lead-engine. --write here brings no consent and no cost.
  - Clients with policies go into a household file through ios_households.py new and add-person (setup
    Step 7); this tool writes leads only.

Exit codes: 0 done, 1 something to fix (file can't be read, no folder, the write failed), 2 bad arguments.
"""

import argparse
import csv
import io
import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
for _p in (str(_SCRIPTS), str(_CLI)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from insured_os import identity, importer, records  # noqa: E402
import ios_optout  # noqa: E402  (the opt-out screen setup Step 7 uses)


class BadArgs(Exception):
    """Arguments that can't be used. The message is plain words."""


class Problem(Exception):
    """Something to fix before this can work. The message is plain words."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


# ---------------------------------------------------------------- arguments


def _row_set(text):
    out = set()
    for bit in re.split(r"[,\s]+", str(text or "").strip()):
        if not bit:
            continue
        m = re.match(r"^(\d+)(?:-(\d+))?$", bit)
        if not m:
            raise BadArgs("%s isn't a row number or a range like 5-9." % bit)
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if b < a or b - a > 100000:
            raise BadArgs("%s isn't a range I can use." % bit)
        out.update(range(a, b + 1))
    return out


def _column_overrides(items):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise BadArgs('--column needs COLUMN=FIELD, for example --column "Lead Date=date_in".')
        col, field = item.rsplit("=", 1)
        field = field.strip().lower().replace(" ", "_").replace("-", "_")
        field = {"full_name": "name", "cell": "mobile", "first": "first_name", "last": "last_name",
                 "product": "product_interest"}.get(field, field)
        if field not in importer.FIELDS:
            raise BadArgs("%s isn't a field I know. Use one of: %s." % (field, ", ".join(importer.FIELDS)))
        out[col.strip()] = field
    return out


# The stop fields --map takes: ios_optout.py's own, plus sms_opt_out (a stop on texts only, which the
# opt-out command records with --channel sms).
STOP_FIELDS = tuple(ios_optout.FLAG_FIELDS) + (importer.SMS_ONLY,)
_SMS_ALIASES = {"sms_optout": importer.SMS_ONLY, "text_opt_out": importer.SMS_ONLY, "texts_opt_out": importer.SMS_ONLY,
                "text_optout": importer.SMS_ONLY, "do_not_text": importer.SMS_ONLY, "no_texts": importer.SMS_ONLY,
                "sms_opted_out": importer.SMS_ONLY, "sms_stop": importer.SMS_ONLY}


def _flag_overrides(items):
    """--map the way ios_optout.py takes it: COLUMN=FIELD or COLUMN=FIELD:value,value."""
    out = {}
    for item in items or []:
        if "=" not in item:
            raise BadArgs('--map needs COLUMN=FIELD, for example --map "DND=dnd".')
        col, field = item.split("=", 1)
        values = []
        if ":" in field:
            field, vals = field.split(":", 1)
            values = [" ".join(v.strip().lower().split()) for v in vals.split(",") if v.strip()]
        field = field.strip().lower().replace(" ", "_").replace("-", "_")
        field = _SMS_ALIASES.get(field, ios_optout.FIELD_ALIASES.get(field, field))
        if field != "ignore" and field not in STOP_FIELDS:
            raise BadArgs("%s isn't a stop field. Use one of: %s, or ignore." % (field, ", ".join(STOP_FIELDS)))
        if values and field == "ignore":
            raise BadArgs("ignore takes no values.")
        out[col.strip()] = (field, values)
    return out


def _find_folder(arg, need):
    try:
        return ios_optout._find_folder(arg)
    except ios_optout.Problem as exc:
        if need or arg:
            raise Problem(str(exc))
        return None


# ---------------------------------------------------------------- the opt-out screen


_STOPISH = re.compile(r"\b(do not|don ?t|dnc|dnd|stop|stopped|remove|removed|unsub\w*|opt\w* ?out|block\w*|dead|"
                      r"no contact|no call|no text|suppress\w*|revoked|cease|harass\w*|lawsuit|attorney)\b")


def _log_keys(data_dir):
    """Every id, phone key and email key that has a stop or a revoked consent line in the logs."""
    keys = set()
    for rel, only_revoked in (("logs/opt-outs.csv", False), ("logs/consent-log.csv", True)):
        for r in records.read_csv(Path(data_dir) / rel):
            if only_revoked and (r.get("action") or "").strip().lower() not in ("revoked", "revoke", "no"):
                continue
            cell = (r.get("person_id") or "").strip()
            if not cell:
                continue
            keys.add(cell)
            keys.update(identity.phone_keys(cell))
            keys.update(identity.email_keys(cell))
    return keys


def _who(data_dir, phones, emails):
    """An identity.Person for this row with every phone and email it has."""
    phone_keys = [records.digits(p)[-10:] for p in phones]
    who = records.person_for(data_dir, None, phone=phone_keys[0] if phone_keys else None,
                             email=emails[0] if emails else None)
    for k in phone_keys:
        if k not in who.phones:
            who.phones.append(k)
    for k in emails:
        if k not in who.emails:
            who.emails.append(k)
    return who


def _stops_in_logs(data_dir, who):
    """The opt-out channels whose dated stops in the logs still stand for this person, e.g. ["sms"] or ["all"]."""
    found = []
    for ch in records.CHANNELS:
        st = records.opt_out_status(data_dir, ch, who, logs_only=True)
        by = st.get("by") or {}
        c = records.stop_channel_name(by.get("channel") or "") if by else ""
        if c and c not in found:
            found.append(c)
    if "all" in found:
        return ["all"]
    return found


def _merge_chans(*lists):
    out = []
    for lst in lists:
        for c in lst or []:
            if c not in out:
                out.append(c)
    return ["all"] if "all" in out else out


def _run_prefix():
    return 'sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/cli/'


def _record_command(data_dir, rec, chans, person_id=""):
    """The ios_optout.py run(s) that record a stop written in a note, one per channel, as a dry run."""
    if person_id:
        who = "--person-id %s" % shlex.quote(person_id)
    elif rec["phones"]:
        who = "--phone %s" % shlex.quote(rec["phones"][0])
    elif rec["emails"]:
        who = "--email %s" % shlex.quote(rec["emails"][0])
    else:
        return ""
    return " && ".join(
        "%sios_optout.py --data-dir %s %s --channel %s --source %s --dry-run --json"
        % (_run_prefix(), shlex.quote(str(data_dir)), who, shlex.quote(ch), shlex.quote("import notes"))
        for ch in (chans or ["all"]))


def _known_person(on_file, rec):
    """The person on file this row matches by phone or email (what the duplicate warning found), or None."""
    if on_file is None:
        return None
    for p in rec["phones"]:
        hit = on_file.by_phone.get(records.digits(p)[-10:])
        if hit is not None:
            return hit
    for e in rec["emails"]:
        hit = on_file.by_email.get(e)
        if hit is not None:
            return hit
    return None


def _status_blocks(value, keywords):
    """Could this status value mean a stop? The same reader as notes: ios_optout's stop words, or a word that
    often marks one ("dead - do not contact")."""
    v = ios_optout._norm_value(value)
    if _STOPISH.search(v):
        return True
    return records.optout_verdict(value, keywords, relayed=True).get("opt_out") != "no"


def screen_rows(data_dir, table, mapping, recs, channel="all", on_file=None, notes_cleared=()):
    """The same screen setup Step 7 runs (ios_optout._read_flags, records.stops_on_file), row by row.
    Rows are matched to their records by place (table.rows, table.extra and recs line up one to one),
    never by the row number the agent sees. Adds "screen" to each record, fills dnc_status, and adds stop
    warnings. Stop columns are read as ios_optout.py reads them; a texts-only column (sms_opt_out) the way
    ios_optout.py reads opted_out with --channel sms. Notes, tags and a vCard NOTE are read with the stop-word
    reader ios_optout.py --said uses: a plain stop there is needs_stop_recorded, a possible one unclear,
    unless the stop is already on file or the agent said the row's notes aren't a stop (notes_cleared).
    Returns the summary counts."""
    if len(table.rows) != len(recs) or len(table.extra) != len(recs):
        raise Problem("The rows and what I read from them don't line up, so I can't screen this list safely.")
    flag_map, sms_cols = {}, []
    for col, field in mapping.flags.items():
        if field == importer.SMS_ONLY:
            sms_cols.append(col)
        else:
            flag_map.setdefault(field, []).append(col)
    extra = {col: set(vals) for col, vals in mapping.flag_values.items()}
    text_cols = mapping.text_columns()
    keywords = records.optout_keywords(data_dir)
    log_keys = _log_keys(data_dir)
    counts = {"needs_stop_recorded": 0, "stopped_on_file": 0, "unclear": 0, "flag_stops_to_record": 0,
              "notes_with_stops": 0, "dnc_differs_on_file": 0}
    for (_row_no, row), info, rec in zip(table.rows, table.extra, recs):
        chans, registry, internal, unclear, why = ios_optout._read_flags(row, flag_map, extra, channel)
        if sms_cols:
            c2, r2, i2, u2, w2 = ios_optout._read_flags(row, {"opted_out": sms_cols}, extra, "sms")
            chans = _merge_chans(chans, c2)
            unclear, why = unclear + u2, why + w2
        phones, emails = rec["phones"], rec["emails"]
        result = {"status": "clear", "file_says": list(chans), "why": ", ".join(why), "on_file": None,
                  "stop_channels": [], "dnc_status": ""}
        dnc = "internal" if internal else registry
        if dnc:
            result["dnc_status"] = dnc
            rec["dnc_status"] = dnc
        if unclear:
            result["unclear"] = ", ".join(unclear)
        note = None
        if rec["row"] not in notes_cleared:
            texts = [str(row.get(c) or "") for c in text_cols] + [str(t) for t in (info.get("free_text") or [])]
            note = importer.note_stop(texts, keywords)
        # Resolving a person reads every record, so only do it when the row could have a stop.
        quick = set(records.digits(p)[-10:] for p in phones) | set(emails)
        for k in list(quick):
            known = (on_file.by_phone.get(k) or on_file.by_email.get(k)) if on_file is not None else None
            if known is not None:
                quick.update(known.keys())
        who = None
        if (phones or emails) and (chans or note or (quick & log_keys)):
            who = _who(data_dir, phones, emails)
        if chans:
            on = records.stops_on_file(data_dir, who, chans) if who is not None else None
            if on is None:
                result["status"] = "needs_stop_recorded"
                counts["flag_stops_to_record"] += 1
                rec["warnings"].append(importer._warn(
                    "stop_needs_recording", "The file says this person asked not to be contacted (%s). Record that "
                                            "stop first with the opt-out tool; I won't add them until it's on file."
                    % result["why"]))
            else:
                result["status"] = "stopped_on_file"
                result["on_file"] = on
                result["stop_channels"] = list(chans)
                rec["warnings"].append(importer._warn(
                    "stop_on_file", "Their stop (%s) is already on file, so they come in with consent no on what "
                                    "it stops." % result["why"]))
        elif who is not None and (set(who.keys()) & log_keys):
            stops = _stops_in_logs(data_dir, who)
            if stops:
                result["status"] = "stopped_on_file"
                result["stop_channels"] = stops
                rec["warnings"].append(importer._warn(
                    "stop_on_file", "This phone or email already has a stop on file (%s), so they come in with "
                                    "consent no on what it stops." % ", ".join(stops)))
        if note is not None:
            counts["notes_with_stops"] += 1
            result["note_says"] = note["matched"]
            result["note_channels"] = list(note["channels"])
            on_n = records.stops_on_file(data_dir, who, note["channels"]) if who is not None else None
            if on_n is not None:
                if result["status"] in ("clear", "stopped_on_file"):
                    result["status"] = "stopped_on_file"
                    result["on_file"] = result["on_file"] or on_n
                    result["stop_channels"] = _merge_chans(result["stop_channels"], note["channels"])
                rec["warnings"].append(importer._warn(
                    "stop_on_file", "The notes mention a stop (\"%s\"), and it's already on file, so they come in "
                                    "with consent no on what it stops." % note["matched"]))
            else:
                person = _known_person(on_file, rec)
                cmd = _record_command(data_dir, rec, note["channels"],
                                      getattr(person, "person_id", "") if person is not None else "")
                if cmd:
                    result["record_command"] = cmd
                if note["verdict"] == "yes":
                    if result["status"] in ("clear", "stopped_on_file", "unclear"):
                        result["status"] = "needs_stop_recorded"
                    rec["warnings"].append(importer._warn(
                        "note_mentions_stop", "The notes say they asked not to be contacted (\"%s\"). Record that "
                                              "stop first (screen.record_command); I won't add them until it's on "
                                              "file." % note["matched"], words=note["matched"]))
                else:
                    if result["status"] in ("clear", "stopped_on_file"):
                        result["status"] = "unclear"
                    rec["warnings"].append(importer._warn(
                        "note_mentions_stop", "The notes may say they asked not to be contacted (\"%s\"). If it "
                                              "plainly reads as a stop, record it (screen.record_command); if you "
                                              "can't tell, ask the agent; if the agent says it isn't one, run again "
                                              "with --notes-not-stops %s. I won't add them until then."
                        % (note["matched"], rec["row"]), words=note["matched"]))
        if unclear and result["status"] == "clear":
            blocking = False
            for u in unclear:
                col, _eq, value = u.partition("=")
                if col not in flag_map.get("status", []) or _status_blocks(value, keywords):
                    blocking = True
            if blocking:
                result["status"] = "unclear"
                rec["warnings"].append(importer._warn(
                    "stop_unclear", "I can't tell whether %s means they asked not to be contacted. Ask the agent; "
                                    "I won't add them until it's settled." % result["unclear"]))
            else:
                rec["warnings"].append(importer._warn(
                    "status_unclear", "The status %s isn't a stop, so I left it alone." % result["unclear"]))
        # A Do Not Call registry listing for someone already on file is never dropped quietly (review 3, 16).
        if registry and not internal:
            person = _known_person(on_file, rec)
            if person is not None:
                have = str(getattr(person, "dnc_status", "") or "").strip().lower()
                want = identity.stricter_dnc([have, registry])
                if identity.dnc_rank(want) > identity.dnc_rank(have):
                    pid = getattr(person, "person_id", "") or ""
                    who_arg = ("--person-id %s" % shlex.quote(pid)) if pid else (
                        "--phone %s" % shlex.quote(phones[0]) if phones else "--email %s" % shlex.quote(emails[0]))
                    command = "%sios_consent.py --data-dir %s %s --dnc %s" % (
                        _run_prefix(), shlex.quote(str(data_dir)), who_arg, shlex.quote(want))
                    result["dnc_command"] = command
                    counts["dnc_differs_on_file"] += 1
                    rec["warnings"].append(importer._warn(
                        "dnc_differs_on_file", "This file says %s is on a Do Not Call registry (%s), but your record "
                                               "says %s. Update it with: %s"
                        % (pid or "this person", registry, have or "nothing", command),
                        person_id=pid, dnc_status=want, command=command))
        if result["status"] in counts:
            counts[result["status"]] += 1
        rec["screen"] = result
    return counts


def _optout_commands(data_dir, mapping, csv_path, channel="all"):
    """The ios_optout.py dry runs that record the stops in the file's stop columns: one for the columns that
    stop what --channel says, and one with --channel sms for texts-only columns (sms_opt_out). Every path
    and --map value is quoted for sh (shlex.quote)."""
    who = []
    for field in ("mobile", "phone", "email", "first_name", "last_name", "name"):
        for col in mapping.fields.get(field, []):
            target = "phone" if field == "mobile" else field
            who.append("--map %s" % shlex.quote("%s=%s" % (col, target)))
    groups = [(channel, [c for c, f in mapping.flags.items() if f != importer.SMS_ONLY]),
              ("sms", [c for c, f in mapping.flags.items() if f == importer.SMS_ONLY])]
    out = []
    for ch, cols in groups:
        if not cols:
            continue
        maps = list(who)
        for col in cols:
            field = mapping.flags[col]
            field = "opted_out" if field == importer.SMS_ONLY else field
            vals = mapping.flag_values.get(col)
            maps.append("--map %s" % shlex.quote("%s=%s%s" % (col, field, (":" + ",".join(vals)) if vals else "")))
        out.append('%sios_optout.py --data-dir %s --import-csv %s %s --channel %s --source import --dry-run --json'
                   % (_run_prefix(), shlex.quote(str(data_dir)), shlex.quote(str(csv_path)), " ".join(maps),
                      shlex.quote(ch)))
    return out


def save_csv(table, mapping, out_path):
    """The table as a plain CSV for the opt-out tool to screen: private columns, notes and other free text
    left out (notes can hold health details; their stops are recorded row by row instead)."""
    dropped = {d["column"] for d in mapping.dropped} | set(mapping.text_columns())
    cols = [c for c in table.header if c not in dropped]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for _n, row in table.rows:
        w.writerow([records._defuse("notes", str(row.get(c) or "")) for c in cols])
    out = Path(out_path).expanduser()
    if out.exists() and not out.is_file():
        raise Problem("There's a folder at %s, not a file." % out)
    from insured_os import paths
    if paths.is_inside_plugin(out):
        raise Problem("I won't write inside the plugin folder. Pick a place in the agent's data folder.")
    paths.write_text_safely(out, buf.getvalue())
    return out


# ---------------------------------------------------------------- deciding and writing


def decide(recs, only, skip, keep_duplicates):
    for rec in recs:
        codes = {w["code"] for w in rec["warnings"]}
        screen = (rec.get("screen") or {}).get("status", "clear")
        if only is not None and rec["row"] not in only:
            rec["write"], rec["write_note"] = "skip", "not one of the rows the agent confirmed"
        elif rec["row"] in skip:
            rec["write"], rec["write_note"] = "skip", "the agent left this row out"
        elif "empty_row" in codes:
            rec["write"], rec["write_note"] = "skip", "nothing in this row"
        elif screen == "needs_stop_recorded":
            rec["write"], rec["write_note"] = "blocked", "their stop has to be recorded first"
        elif screen == "unclear":
            rec["write"], rec["write_note"] = "blocked", "a possible stop needs the agent's answer first"
        elif "wider_than_header" in codes:
            rec["write"], rec["write_note"] = "blocked", "a value past the last column name needs the agent's answer"
        elif not keep_duplicates and "duplicate_on_file" in codes:
            rec["write"], rec["write_note"] = "skip", "already on file"
        elif not keep_duplicates and "duplicate_in_file" in codes:
            rec["write"], rec["write_note"] = "skip", "a repeat of an earlier row in this file"
        else:
            rec["write"], rec["write_note"] = "ready", ""


def _name(rec):
    return " ".join(x for x in (rec.get("first_name"), rec.get("last_name")) if x) or \
        (rec.get("phones") or rec.get("emails") or ["row %s" % rec["row"]])[0]


def _message(out, recs, wrote):
    c = out["counts"]
    parts = ["Read %d row%s from %s." % (c["rows"], "" if c["rows"] == 1 else "s", out["file"])]
    if out["columns"]["dropped"]:
        parts.append("Left out %s (private, never stored)." % ", ".join(d["column"] for d in out["columns"]["dropped"]))
    trimmed = c["warnings"].get("notes_private_dropped", 0)
    if trimmed:
        parts.append("Left private details out of %d note%s (health, ID, policy, birth date or bank details "
                     "never go in a lead's notes)." % (trimmed, "" if trimmed == 1 else "s"))
    if c["warnings"].get("wider_than_header"):
        parts.append("%d row%s have values past the last column name; ask the agent what that column holds."
                     % (c["warnings"]["wider_than_header"], "" if c["warnings"]["wider_than_header"] == 1 else "s"))
    if out["columns"]["date_in_column"]:
        parts.append("date_in comes from the %s column." % out["columns"]["date_in_column"])
    else:
        parts.append("No inquiry or form date column, so date_in stays blank.")
    parts.append("No consent was brought over: it's unknown for everyone until there's proof.")
    scr = out.get("screen") or {}
    if scr.get("ran"):
        if scr.get("needs_stop_recorded"):
            how = [x for x, on in (("optout_command", scr.get("flag_stops_to_record")),
                                   ("note_stop_commands", scr.get("note_stop_commands"))) if on]
            parts.append("%d asked not to be contacted and that isn't recorded yet: record those stops first "
                         "(%s), then run this again." % (scr["needs_stop_recorded"], " and ".join(how) or
                                                          "with ios_optout.py"))
        if scr.get("stopped_on_file"):
            parts.append("%d already have a stop on file." % scr["stopped_on_file"])
        if scr.get("unclear"):
            parts.append("%d have a possible stop the agent needs to explain." % scr["unclear"])
        if scr.get("notes_with_stops"):
            parts.append("%d mention a stop in their notes: each one is held back until that stop is recorded "
                         "(record_command) or the agent says it isn't one (--notes-not-stops)."
                         % scr["notes_with_stops"])
        if scr.get("dnc_differs_on_file"):
            parts.append("%d already on file are on a Do Not Call registry your records don't show yet: run the "
                         "ios_consent.py command in their dnc_differs_on_file warning." % scr["dnc_differs_on_file"])
    if wrote is None:
        parts.append("%d ready to add, %d blocked, %d skipped. Nothing was written." % (c["ready"], c["blocked"],
                                                                                         c["skipped"]))
    else:
        parts.append("Added %d to leads/open-leads.csv. %d not added." % (len(wrote), len(out["not_written"])))
    return " ".join(parts)


def run(args):
    if bool(args.file) == bool(args.rows_json):
        raise BadArgs("Give the book with --file, or the rows Claude read with --rows-json (one or the other).")
    if args.only_rows and args.skip_rows:
        raise BadArgs("Use --only-rows or --skip-rows, not both.")
    only = _row_set(args.only_rows) if args.only_rows else None
    skip = _row_set(args.skip_rows) if args.skip_rows else set()
    notes_cleared = _row_set(args.notes_not_stops) if args.notes_not_stops else set()
    overrides = _column_overrides(args.column)
    flags = _flag_overrides(args.map)
    today = None
    if args.today:
        today = importer.parse_date(args.today)
        if today is None or not re.match(r"^\d{4}-\d{2}-\d{2}$", args.today.strip()):
            raise BadArgs("--today needs a date like 2026-11-16.")
    if args.channel not in records.OPT_OUT_CHANNELS:
        raise BadArgs("--channel must be one of: %s." % ", ".join(records.OPT_OUT_CHANNELS))

    data_dir = _find_folder(args.data_dir, need=bool(args.write or args.screen_optouts))
    if data_dir is not None:
        data_dir = Path(data_dir).resolve()
    try:
        if args.file:
            table = importer.read_table(args.file)
        else:
            if args.rows_json == "-":
                text = sys.stdin.read()
                label = "rows-json"
            else:
                src = Path(args.rows_json).expanduser()
                if not src.is_file():
                    raise Problem("There's no file at %s." % src)
                text = src.read_text(encoding="utf-8-sig")
                label = src.name
            table = importer.read_rows_json(text, label)
    except importer.ImportProblem as exc:
        raise Problem(str(exc))

    missing = [c for c in list(overrides) + list(flags) if c.lower() not in {h.lower() for h in table.header}]
    if missing:
        raise BadArgs("The file has no column called %s. Its columns are: %s."
                      % (", ".join(missing), ", ".join(table.header)))
    numbers = [n for n, _r in table.rows]
    if len(set(numbers)) != len(numbers):
        raise Problem("Two rows in this list have the same row number, so I can't tell them apart safely. "
                      "Number the rows straight through and try again.")
    mapping = importer.map_columns(table.header, overrides, flags, table.seen_dropped, table.extra_columns)
    on_file = importer.OnFile(data_dir)
    if on_file.problem and (args.write or args.screen_optouts):
        raise Problem("I couldn't read your records to check for people already on file. %s" % on_file.problem)
    recs = importer.normalize(table, mapping, on_file, today=today, source_label=args.source or "import")

    out = {"ok": True, "mode": "write" if args.write else "preview", "format": table.format,
           "file": table.source_file, "data_dir": str(data_dir) if data_dir else "",
           "columns": mapping.to_dict()}
    if table.sheet:
        out["sheet"] = table.sheet
    notes = list(table.notes)
    if data_dir is None:
        notes.append("No Insured OS folder found, so I couldn't check for people already on file.")
    elif on_file.problem:
        notes.append("I couldn't read your records to check for duplicates: %s" % on_file.problem)

    screen = {"ran": False}
    if args.screen_optouts or args.write:
        try:
            counts = screen_rows(data_dir, table, mapping, recs, args.channel, on_file, notes_cleared)
        except records.UnreadableFileError as exc:
            raise Problem("I couldn't read the opt-out logs, so I can't screen this list. %s %s" % (exc.reason, exc.fix))
        screen = {"ran": True, "stop_columns": dict(mapping.flags), "channel": args.channel}
        screen.update(counts)
        if counts["flag_stops_to_record"]:
            # The opt-out tool reads a plain CSV whose first line is the column names. Anything else (an .xlsx,
            # a .vcf, JSON rows, a CSV with a title line or unnamed columns) is saved as a CSV first.
            direct = (table.format == "csv" and args.file and not table.title_lines and not table.extra_columns)
            if direct:
                target = str(Path(args.file).expanduser().resolve())
                screen["save_csv_first"] = False
            else:
                target = args.save_csv or "<a CSV in the data folder>"
                if args.save_csv:
                    target = str(Path(args.save_csv).expanduser().resolve())
                screen["save_csv_first"] = not bool(args.save_csv)
            commands = _optout_commands(data_dir, mapping, target, args.channel)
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
    if args.save_csv:
        saved = save_csv(table, mapping, args.save_csv)
        out["saved_csv"] = str(saved)
    out["screen"] = screen

    decide(recs, only, skip, args.keep_duplicates)
    wrote = None
    if args.write:
        ready = [r for r in recs if r["write"] == "ready"]
        rows = []
        for rec in ready:
            row = importer.lead_row(rec, "")
            importer.apply_stops(row, (rec.get("screen") or {}).get("stop_channels") or [])
            rows.append(row)
        ids = []
        if rows:
            try:
                ids = importer.append_leads(data_dir, rows, on_file.ids)
            except records.UnreadableFileError as exc:
                raise Problem("I couldn't read leads/open-leads.csv, so nothing was added. %s %s" % (exc.reason, exc.fix))
            except OSError as exc:
                raise Problem("I couldn't save leads/open-leads.csv (%s), so nothing was added. If it's open in "
                              "Excel, close it and try again." % exc.__class__.__name__)
        for rec, lid, row in zip(ready, ids, rows):
            rec["lead_id"] = lid
            rec["write"] = "written"
            if row.get("status") == "opted_out" or row.get("consent_sms") == "no" or row.get("consent_call") == "no":
                rec["write_note"] = "added with consent no on what their stop covers"
        wrote = [{"row": r["row"], "lead_id": r["lead_id"], "name": _name(r)} for r in ready]
        out["written"] = wrote
        out["file_written"] = importer.LEADS_FILE if wrote else ""
        out["not_written"] = [{"row": r["row"], "name": _name(r), "why": r["write_note"]}
                              for r in recs if r["write"] in ("blocked", "skip")]
        if wrote:
            out["next"] = ("Run ios_settings.py --mark-step import_book. Then bring over any consent that has proof "
                           "with ios_consent.py --grant, one channel at a time.")

    warn_counts = {}
    for r in recs:
        for w in r["warnings"]:
            warn_counts[w["code"]] = warn_counts.get(w["code"], 0) + 1
    out["counts"] = {"rows": len(recs),
                     "ready": sum(1 for r in recs if r["write"] in ("ready", "written")),
                     "blocked": sum(1 for r in recs if r["write"] == "blocked"),
                     "skipped": sum(1 for r in recs if r["write"] == "skip"),
                     "warnings": warn_counts}
    out["rows"] = recs
    out["notes"] = notes
    out["message"] = _message(out, recs, wrote)
    return out


def main(argv=None) -> int:
    parser = _Parser(description="Read a book (CSV, .xlsx, .vcf or rows as JSON) and add confirmed rows as leads.")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--file", help="the book: a .csv, .xlsx or .vcf file")
    parser.add_argument("--rows-json", help="rows Claude read from a screenshot or PDF, as JSON (a file, or - for stdin)")
    parser.add_argument("--screen-optouts", action="store_true", help="run setup's opt-out screen on every row")
    parser.add_argument("--channel", default="all", help="what a plain stop column stops (default all), as in ios_optout.py")
    parser.add_argument("--map", action="append", default=[], metavar="COLUMN=FIELD",
                        help="a stop column for the screen, as ios_optout.py takes it (dnd, opted_out, unsubscribed, "
                             "dnc, status[:values]), sms_opt_out for a stop on texts only, or ignore")
    parser.add_argument("--column", action="append", default=[], metavar="COLUMN=FIELD",
                        help="say what a column holds: %s" % ", ".join(importer.FIELDS))
    parser.add_argument("--source", help='the lead source for rows with no source column (default "import")')
    parser.add_argument("--save-csv", help="also save the rows as a CSV (private columns left out) for ios_optout.py")
    parser.add_argument("--write", action="store_true", help="add the confirmed rows to leads/open-leads.csv")
    parser.add_argument("--only-rows", help="with --write: only these row numbers (2,5-9)")
    parser.add_argument("--skip-rows", help="with --write: every ready row but these")
    parser.add_argument("--keep-duplicates", action="store_true", help="with --write: add rows already on file too")
    parser.add_argument("--notes-not-stops", metavar="ROWS",
                        help="rows (7,12) whose notes the agent checked and says aren't a stop")
    parser.add_argument("--today", help="the date to treat as today (2026-11-16), for tests")
    parser.add_argument("--json", action="store_true", help="print JSON (always on)")
    args = parser.parse_args(argv)
    try:
        out = run(args)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except Problem as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        return 1
    except records.UnreadableFileError as exc:
        print(json.dumps({"ok": False, "error": "%s %s" % (exc.reason, exc.fix)}, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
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


# Public names for helpers other tools reuse (lead-engine's ios_leads.py). The underscore names stay as aliases.
find_folder, row_set, column_overrides, flag_overrides, optout_commands = (
    _find_folder, _row_set, _column_overrides, _flag_overrides, _optout_commands)


if __name__ == "__main__":
    sys.exit(_quiet_main())
