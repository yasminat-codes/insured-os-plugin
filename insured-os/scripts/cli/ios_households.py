"""Households: the household map, a copy safe to share, duplicates, consent, and careful record changes.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_households.py map clients/johnson
    scripts/run scripts/cli/ios_households.py map --household "the Johnsons"
    scripts/run scripts/cli/ios_households.py share --household smith
    scripts/run scripts/cli/ios_households.py prep --household johnson
    scripts/run scripts/cli/ios_households.py find --name "Ana Rivera" --phone "215-555-0199"
    scripts/run scripts/cli/ios_households.py consent --person-id p-ana-rivera
    scripts/run scripts/cli/ios_households.py forget-plan --household lee
    scripts/run scripts/cli/ios_households.py new --last-name Nguyen --state CA \
        --person "Linh Nguyen|self|insured|1985-02-11|215-555-0190|linh@example.com" --person "Bao Nguyen|spouse"
    scripts/run scripts/cli/ios_households.py new --from-lead PA-L-003
    scripts/run scripts/cli/ios_households.py add-person --household nguyen --name "An Nguyen" \
        --relationship child --birthday 2018-04-02
    scripts/run scripts/cli/ios_households.py set --household nguyen --person-id p-linh-nguyen \
        --field phone --value "215-555-0191"
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
Add --json for machine output. Both work before or after the command
(ios_households.py --data-dir X find ... and ios_households.py find ... --data-dir X).

map PATH | --household WHICH
    (--household also takes a household folder path, like PATH.)
    Who in the household is covered, who has an application in progress,
    and who isn't covered yet: those are the "next conversations", in calm
    words, never pressure. Someone with a stop on file (or on the agent's
    own do-not-call list) is listed as not for outreach instead. PATH is a
    household folder or its household.md; WHICH is a slug, a household
    name ("the Johnsons") or a member's full name. --today YYYY-MM-DD for
    ages. Reads only.
prep PATH | --household WHICH [--today YYYY-MM-DD]
    A one-page prep sheet for a meeting (the meetings skill): Who, Household,
    What we know (coverage, beneficiaries, the last few touches and open
    next steps), Goals (only what's on file) and Open questions (who isn't
    covered yet, missing facts, dates coming up). Built on the map, with the
    same private fields held back: no notes, health notes, policy numbers
    or commission. Reads only.
show PATH | --household WHICH [--private health_notes|policy_number|notes|commission]
    The agent's own view: people, how they fit, contact details, consent per
    channel as the check reads it, coverage, the next review. Private fields
    show as "(private, on file)" unless asked for by name; free-text notes
    are counted, not shown, unless --private notes. What the notes say about
    sharing (an okay, or a no, to keep someone in the loop) and about
    reaching people (texting, calls, a preference) is shown, sentence by
    sentence, when the compliance engine's own scans find nothing private in
    it. Use this instead of opening the household file. Reads only.
share PATH | --household WHICH [--prepared-by NAME]
    A plain copy to hand on, with private details left out: health notes,
    policy numbers, commission, Social Security, bank and ID numbers,
    consent and do-not-call details, birthdays, phones, emails and every
    free-text note. The text is scanned again with the compliance engine's
    own checks before it's printed. After the copy, for the agent only: what
    was left out and where those details can be had (the agent or the
    carrier), and what the notes say about sharing, or that they say
    nothing. Reads only; saves nothing.
find --name / --phone / --email
    Everyone on file who could be this person, by full name, part of a name
    ("Linda", "Chen"), phone or email, with their household and any stop kept
    in their records. Prints no profile. More than one match, or a match on
    some details but not others, is a question for the agent before adding,
    merging or recording anything. Reads only.
consent --person-id / --phone / --email / --name
    Consent for each channel the way the compliance check reads it (the
    consent and opt-out logs win over the household file). "proof" is
    "written" only for a yes with a date, a source and a wording reference
    that passes the engine's own wording test (on the list, in use by then,
    used where they agreed); "spoken" when there's no wording; "unproven:
    <why>" otherwise. Reads only. New consent: ios_consent.py --grant.
forget-plan --household WHICH
    What removing this household would take away, and what always stays:
    every log line (opt-outs, consent, touches, compliance, approvals), and a
    short record (name, phones, emails, consent and Do Not Call lines) for
    anyone with a stop, so it keeps working on every number and email they
    have, even with deletes switched off. Reads only.
forget --household WHICH --confirmed
    Does it, after the agent saw the plan and said yes. Files it can't delete
    (Cowork with deletes off) are emptied and listed for the agent to delete.
new --last-name NAME [--state XX] [--channel sms|email|whatsapp|phone]
    [--person "Full Name|relationship|role|birthday|phone|email"] ...
    Makes clients/<slug>/household.md in the template's shape. Consent is
    left blank (unknown). Birthdays are YYYY-MM-DD; one phone and one email
    per field. Stops with exit 3 when someone with the same name, phone or
    email is already on file; ask the agent, then add --confirmed-new if
    they say it's someone else.
new --from-lead LEAD_ID [--lead-status presented|app_submitted|issued] [--last-name NAME]
    [--state XX] [--channel ...] [--person ...]
    A lead who became a client. The lead is the first person (name, phone,
    email and state from their row); the household and their block carry
    source_lead_id, so the lead's log lines count for the client. The
    duplicate question is skipped for that one lead only. The lead's status
    moves forward (default app_submitted), never off opted_out,
    not_interested or bad_number. Stops come along (dnc_status, revoked
    consent, and every stop written again under the client's number and
    email). Consent isn't copied into the block: a yes the lead gave stays in
    the consent log and counts for the client, for the number it was given
    for and with the wording they saw.
add-person --household WHICH --name NAME [--relationship R] [--role R]
    [--birthday D] [--phone P] [--email E] [--confirmed-new]
    One more person block, and their id added to members.
set --household WHICH --person-id ID --field KEY --value VALUE [--source S] [--drop OLD]
    Changes one field. Consent fields and dnc_status are refused (use
    ios_consent.py or ios_optout.py), and so are person_id and
    household_id. Every phone and email key keeps its old value in a spare
    (phone_2, alt_phone; email_2, alt_email), so a stop kept under it still
    counts; with no spare free, dropping it needs --drop OLD, and one with a
    stop under it is never dropped. state, time_zone, last_purchase_date and
    last_inquiry_date need --source (they change licensing, quiet hours or
    Do Not Call), and a date can't be in the future. A new number for
    someone with a written yes prints a warning: automated or marketing
    texts and calls to it wait for a new written yes.
set-household --household WHICH --field preferred_channel|next_review|name|primary_person_id|state --value V
    Changes one household field (state needs --source).
note --household WHICH --add "TEXT" | --old "TEXT" --new "TEXT"
    --add puts one dated line under "# Household notes" (an okay to share,
    a preference). --old/--new brings one out-of-date note up to date (the
    words as show printed them), dated. A note with a number or a health
    detail is refused: those have their own fields.
set-policy --household WHICH --policy-id ID --field beneficiaries --value "p-id:100:primary, ..."
    Changes a policy's beneficiaries in the file (shares add up to 100 per
    type, everyone already in the household). The carrier's form, signed by
    the owner, is what makes it real.
--dry-run (new, add-person, set, set-household, note, set-policy) shows what
would change and writes nothing.

Exit codes: 0 done, 1 something is wrong (no folder, not found, a file that
can't be read or saved), 2 bad arguments, 3 a question for the agent first
(two households match, or the person may already be on file).
"""

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import households, paths, records  # noqa: E402


class BadArgs(Exception):
    pass


class Problem(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _folder(arg, required=True):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise Problem("There's no folder at %s." % target)
        return target
    found = paths.find_data_folder()
    if found is not None:
        return found
    if not required:
        return None
    raise Problem(paths.missing_folder_message() or "I can't find your Insured OS folder.")


def _today(arg):
    if not arg:
        return None  # the agent's own day, worked out from their time zone where it's used
    try:
        return datetime.strptime(arg, "%Y-%m-%d").date()
    except ValueError:
        raise BadArgs("--today is a date like 2026-11-16.")


def _household_dir(args, data_dir_required=False):
    """(household folder, data folder or None)."""
    if getattr(args, "path", None):
        p = Path(args.path).expanduser()
        if not p.exists() and not Path(args.path).is_absolute():
            dd = _folder(args.data_dir, required=False)
            if dd is not None and (dd / args.path).exists():
                p = dd / args.path
        if not p.exists():
            raise Problem("There's no household at %s." % args.path)
        folder = p if p.is_dir() else p.parent
        dd = Path(args.data_dir).expanduser() if args.data_dir else households.data_folder_of(folder / "household.md")
        if data_dir_required and dd is None:
            dd = _folder(None)
        return folder, dd
    if not getattr(args, "household", None):
        raise BadArgs("Say which household: a folder path, or --household with its name.")
    as_path = Path(args.household).expanduser()
    if ("/" in args.household or "\\" in args.household) and households.household_file(as_path).is_file():
        # --household given a folder (references/golden/johnson): the same as the path form.
        args.path = args.household
        return _household_dir(args, data_dir_required)
    dd = _folder(args.data_dir)
    return households.find_household(dd, args.household), dd


def _parse_person(spec):
    parts = [p.strip() for p in spec.split("|")]
    keys = ("name", "relationship", "role", "birthday", "phone", "email")
    if not parts or not parts[0]:
        raise BadArgs("--person starts with the full name: \"Linh Nguyen|self|insured|1985-02-11|phone|email\".")
    return {k: (parts[i] if i < len(parts) else "") for i, k in enumerate(keys)}


def cmd_map(args, out):
    folder, dd = _household_dir(args)
    m = households.household_map(folder, today=_today(args.today), data_dir=dd)
    out.update({"ok": True, "map": m})
    return households.map_text(m)


def cmd_share(args, out):
    folder, _dd = _household_dir(args)
    s = households.share_copy(folder, today=_today(args.today), prepared_by=args.prepared_by or "")
    out.update({"ok": True, "share": s})
    text = s["text"].rstrip("\n")
    note = "\n\n(Left out of this copy: %s.)" % ", ".join(s["left_out"]) if s["left_out"] else ""
    if s["caught"]:
        note += "\n(%s)" % " ".join(s["caught"])
    note += "\n\nFor you, not part of the copy:\n- %s" % s["left_out_words"]
    if s["notes_about_sharing"]:
        note += "\n- What the notes say about sharing: %s" % " ".join(s["notes_about_sharing"])
    elif s["sharing_notes_withheld"]:
        note += ("\n- A note about sharing holds a private detail, so it isn't shown. Read it with show "
                 "--private notes before you hand this on.")
    else:
        note += "\n- Nothing in the notes says the client okayed sharing this. Check with them before you hand it on."
    return text + note


def cmd_note(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    if bool(args.add) == bool(args.old):
        raise BadArgs("Use --add \"TEXT\" for a new note, or --old \"TEXT\" --new \"TEXT\" to change one.")
    if args.old and not args.new:
        raise BadArgs("--old needs --new: what the note should say now.")
    if args.add:
        r = households.add_note(dd, folder, args.add, today=_today(args.today), dry_run=args.dry_run)
        out.update({"ok": True, "note": r})
        return "%s note: %s" % ("Would add" if args.dry_run else "Added", r["note"])
    r = households.replace_note(dd, folder, args.old, args.new, today=_today(args.today), dry_run=args.dry_run)
    out.update({"ok": True, "note": r})
    return "%s \"%s\" to \"%s\"." % ("Would change" if args.dry_run else "Changed", r["old"], r["new"])


def cmd_find(args, out):
    if not (args.name or args.phone or args.email):
        raise BadArgs("Give --name, --phone or --email.")
    dd = _folder(args.data_dir)
    r = households.find_people(dd, name=args.name or "", phone=args.phone or "", email=args.email or "")
    out.update({"ok": True, "find": r})
    if not r["matches"]:
        return "No one on file matches. Nothing was changed."
    lines = []
    for h in r["matches"]:
        where = ", ".join(h["households"]) or ", ".join(sorted({x["file"] for x in h["records"] if x["file"]}))
        bits = "matches on %s" % " and ".join(h["matched_on"])
        if h["differs_on"]:
            bits += ", but a different %s" % " and ".join(h["differs_on"])
        line = "- %s (%s, %s): %s." % (h["name"] or "No name", h["person_id"], where or "no household", bits)
        if h["file_only_stops"]:
            line += " Stops in their records: %s." % "; ".join(h["file_only_stops"])
        if h["merged_into"]:
            line += " Linked to %s (merged)." % h["merged_into"]
        lines.append(line)
    if len(r["matches"]) > 1:
        head = "More than one person could be this. Ask the agent which one. Nothing was changed."
    elif r["possible_duplicate"]:
        head = "This may be someone already on file. Ask the agent before adding or merging. Nothing was changed."
    else:
        head = "Already on file. Nothing was changed."
    return head + "\n" + "\n".join(lines)


_CH_WORDS = {"sms": "Texts", "call": "Calls", "email": "Email", "whatsapp": "WhatsApp"}


def cmd_consent(args, out):
    if not (args.person_id or args.phone or args.email or args.name):
        raise BadArgs("Say who: --person-id, --phone, --email or --name.")
    dd = _folder(args.data_dir)
    r = households.consent_summary(dd, person_id=args.person_id or "", phone=args.phone or "",
                                   email=args.email or "", name=args.name or "")
    out.update({"ok": True, "consent": r})
    lines = ["Consent for %s (%s), as the compliance check reads it:" % (r["name"] or r["person_id"], r["person_id"])]
    for ch in records.CHANNELS:
        c = r["consent"][ch]
        st = c["status"] or "unknown"
        detail = ", ".join(b for b in (c["date"], c["source"], ("wording " + c["wording_ref"]) if c["wording_ref"] else "") if b)
        line = "- %s: %s%s" % (_CH_WORDS[ch], st, (" (%s)" % detail) if detail else "")
        if c.get("number"):
            line += ", for the number ending %s" % c["number"][-4:]
        if c["proof"] == "written":
            line += ". A written yes"
        elif c["proof"] == "on record":
            line += ". On record (email needs no wording)"
        elif c["proof"] == "spoken":
            line += ". Not a written yes (no wording): fine to reply by hand, not for automated or marketing messages"
        elif c["proof"]:
            line += ". Not a written yes the check accepts: %s" % c["proof"].split(": ", 1)[-1]
        if c["note"]:
            line += ". " + c["note"]
        lines.append(line)
    if r["dnc_status"]:
        lines.append("- Do Not Call: %s" % r["dnc_status"])
    return "\n".join(lines)


def cmd_forget_plan(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.forget_plan(dd, folder)
    out.update({"ok": True, "plan": r})
    lines = ["Removing the %s profile would take away:" % r["household"]["name"]]
    lines += ["- %s" % f for f in r["remove_files"]]
    if r["keep_record_for"]:
        lines.append("Except a short record for anyone with a stop, so the stop keeps working on every number and "
                     "email they have (name, phones, emails, consent and Do Not Call lines only):")
        lines += ["- %s: %s" % (k["name"] or k["person_id"], ", ".join(k["phones"] + k["emails"]) or "no contact on file")
                  for k in r["keep_record_for"]]
    if r["lead_rows"] or r["crm_rows"]:
        lines.append("Their rows elsewhere stay unless the agent asks (a row with a stop on it always stays):")
        lines += ["- %s in %s" % (x["name"] or x["id"], x["file"]) for x in r["lead_rows"] + r["crm_rows"]]
    lines.append("What stays, always (it proves you honored a stop and keeps blocking messages if they come back):")
    lines += ["- %s: %d line%s about them" % (k, v, "" if v == 1 else "s") for k, v in r["logs_kept"].items()]
    lines.append("- logs/compliance-log.csv and logs/approvals.jsonl, as they are")
    if r["policies_on_record"]:
        lines.append("Policies on record (your state and carriers may require you to keep records of business you "
                     "wrote; check with your agency or compliance contact before removing them):")
        lines += ["- %s, %s, %s" % (p["product"], p["carrier"] or "carrier not set", p["status"])
                  for p in r["policies_on_record"]]
    lines.append("Nothing was changed. After the agent says yes: forget --household %s --confirmed."
                 % r["household"]["slug"])
    return "\n".join(lines)


def cmd_forget(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.forget(dd, folder, confirmed=args.confirmed, today=_today(args.today))
    out.update({"ok": True, "forget": r})
    lines = ["Removed the %s profile." % r["household"]["name"]]
    if r["removed"]:
        lines.append("Removed: %s." % ", ".join(r["removed"]))
    if r["kept_record"]:
        lines.append("Kept a short record in %s for %s, so their stops keep working. Every log line stays." % (
            r["kept_record"], ", ".join(k["name"] or k["person_id"] for k in r["kept_people"])))
    else:
        lines.append("Every log line stays.")
    if r["left_for_agent"]:
        lines.append("This folder doesn't allow deletes, so these were emptied instead; delete them yourself when "
                     "you can: %s." % ", ".join(r["left_for_agent"]))
    return "\n".join(lines)


def cmd_new(args, out):
    dd = _folder(args.data_dir)
    people = [_parse_person(p) for p in (args.person or [])]
    if args.from_lead:
        r = households.new_household_from_lead(dd, args.from_lead, last_name=args.last_name or "",
                                               state=args.state or "", people=people,
                                               preferred_channel=args.channel or "",
                                               lead_status=args.lead_status or "app_submitted",
                                               confirmed_new=args.confirmed_new, dry_run=args.dry_run)
        out.update({"ok": True, "new": r})
        lines = ["%s %s for lead %s, with %d %s (%s). The household and %s's block carry source_lead_id: %s." % (
            "Would make" if args.dry_run else "Made", r["file"], r["lead_id"], len(r["person_ids"]),
            "person" if len(r["person_ids"]) == 1 else "people", ", ".join(r["person_ids"]), r["person_ids"][0],
            r["lead_id"])]
        if r["lead_status_changed"]:
            lines.append("%s the lead's status from %s to %s in %s." % (
                "Would move" if args.dry_run else "Moved", r["lead_status_before"] or "blank",
                r["lead_status_after"], r["lead_file"]))
        else:
            lines.append("The lead's status stays %s." % (r["lead_status_before"] or "blank"))
        if r.get("carried"):
            lines.append("Carried from the lead: %s." % ", ".join("%s %s" % (k, v) for k, v in r["carried"].items()))
        if r.get("stops_carried"):
            lines.append("Wrote %d stop%s kept about the lead again under the client's number and email, so they "
                         "keep matching." % (len(r["stops_carried"]), "" if len(r["stops_carried"]) == 1 else "s"))
        lines.append(r["consent_note"])
        return "\n".join(lines)
    if not args.last_name:
        raise households.HouseholdError("Give the family's last name with --last-name (or --from-lead <lead id> "
                                        "to make the household from a lead).")
    r = households.new_household(dd, args.last_name, state=args.state or "", people=people,
                                 preferred_channel=args.channel or "", confirmed_new=args.confirmed_new,
                                 dry_run=args.dry_run)
    out.update({"ok": True, "new": r})
    return "%s %s with %d %s (%s). Consent is blank (unknown) until it's recorded with its date, source and wording." % (
        "Would make" if args.dry_run else "Made", r["file"], len(r["person_ids"]),
        "person" if len(r["person_ids"]) == 1 else "people", ", ".join(r["person_ids"]) or "no one yet")


def cmd_add_person(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.add_person(dd, folder, args.name, relationship=args.relationship or "", role=args.role or "",
                              birthday=args.birthday or "", phone=args.phone or "", email=args.email or "",
                              confirmed_new=args.confirmed_new, dry_run=args.dry_run)
    out.update({"ok": True, "added": r})
    return "%s %s to %s. Consent is blank (unknown) until it's recorded." % (
        "Would add" if args.dry_run else "Added", r["person_id"], r["file"])


def cmd_set(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.set_person_field(dd, folder, args.person_id, args.field, args.value, source=args.source or "",
                                    drop=args.drop or "", today=_today(args.today), dry_run=args.dry_run)
    out.update({"ok": True, "set": r})
    if not r["changed"]:
        return "%s already says that. Nothing changed." % args.field
    msg = "%s %s for %s." % ("Would change" if args.dry_run else "Changed", ", ".join(r["changed"]), args.person_id)
    if r["kept_old_in"]:
        msg += " The old %s stays in %s, so a stop kept under it still counts." % (args.field, r["kept_old_in"])
    if r["dropped"]:
        msg += " %s was dropped, as the agent asked." % r["dropped"]
    if r["opens"]:
        msg += " Note: %s." % r["opens"]
    if r["consent_warning"]:
        msg += "\n" + r["consent_warning"]
    return msg


def cmd_set_household(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.set_household_field(dd, folder, args.field, args.value, source=args.source or "",
                                       today=_today(args.today), dry_run=args.dry_run)
    out.update({"ok": True, "set_household": r})
    if not r["written"] and not args.dry_run:
        return "%s already says that. Nothing changed." % args.field
    return "%s %s to %s." % ("Would set" if args.dry_run else "Set", args.field, r["value"] or "blank")


def cmd_set_policy(args, out):
    folder, dd = _household_dir(args, data_dir_required=True)
    r = households.set_policy_field(dd, folder, args.policy_id, args.field, args.value, dry_run=args.dry_run)
    out.update({"ok": True, "set_policy": r})
    who = "; ".join("%s %s %s" % (b["person"], b["share"], b["type"]) for b in r["beneficiaries"])
    return ("%s the beneficiaries on %s in the file: %s. The carrier's change form, signed by the owner, is what "
            "makes it real." % ("Would set" if args.dry_run else "Set", args.policy_id, who))


def cmd_prep(args, out):
    folder, dd = _household_dir(args)
    s = households.prep_sheet(folder, today=_today(args.today), data_dir=dd)
    out.update({"ok": True, "prep": s})
    return households.prep_text(s)


def cmd_show(args, out):
    folder, dd = _household_dir(args)
    s = households.show(folder, private=args.private or [], today=_today(args.today), data_dir=dd)
    out.update({"ok": True, "show": s})
    return households.show_text(s)


def main(argv=None) -> int:
    parser = _Parser(description="Household map, a copy safe to share, duplicates, consent and record changes.")
    # Accepted before the command too (ios_households.py --data-dir X find ...); the one after the command wins.
    parser.add_argument("--data-dir", dest="data_dir_top", metavar="DATA_DIR",
                        help="the data folder (before or after the command)")
    parser.add_argument("--json", dest="json_top", action="store_true", help="print JSON")
    sub = parser.add_subparsers(dest="cmd")

    def common(p, household=True, path=False):
        p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
        p.add_argument("--json", action="store_true", help="print JSON")
        if path:
            p.add_argument("path", nargs="?", help="a household folder or its household.md")
        if household:
            p.add_argument("--household", help="slug, household name or a member's full name")

    p = sub.add_parser("map", help="who is covered and the next conversations")
    common(p, path=True)
    p.add_argument("--today", help="YYYY-MM-DD, for ages")
    p = sub.add_parser("prep", help="a one-page prep sheet for a meeting (meetings skill), private fields left out")
    common(p, path=True)
    p.add_argument("--today", help="YYYY-MM-DD, for ages and dates")
    p = sub.add_parser("show", help="the agent's view of a household, private fields held back")
    common(p, path=True)
    p.add_argument("--today", help="YYYY-MM-DD, for ages")
    p.add_argument("--private", action="append", choices=list(households.SHOWABLE_PRIVATE),
                   help="show this private field (the agent asked for it by name)")
    p = sub.add_parser("share", help="a copy safe to hand on, private details left out")
    common(p, path=True)
    p.add_argument("--today", help="YYYY-MM-DD for the date line")
    p.add_argument("--prepared-by", help="the agent's name for the date line")
    p = sub.add_parser("find", help="possible duplicates")
    common(p, household=False)
    for flag in ("--name", "--phone", "--email"):
        p.add_argument(flag)
    p = sub.add_parser("consent", help="consent per channel, as the check reads it")
    common(p, household=False)
    for flag in ("--person-id", "--phone", "--email", "--name"):
        p.add_argument(flag)
    p = sub.add_parser("forget-plan", help="what removing a household takes away and what stays")
    common(p, path=True)
    p = sub.add_parser("forget", help="remove a household's profile after the agent's yes")
    common(p, path=True)
    p.add_argument("--confirmed", action="store_true", help="the agent saw the plan and said yes")
    p.add_argument("--today", help="YYYY-MM-DD for the removal date")
    p = sub.add_parser("new", help="a new household")
    common(p, household=False)
    p.add_argument("--last-name", help="the family's last name (with --from-lead, the lead's own by default)")
    p.add_argument("--from-lead", metavar="LEAD_ID", help="a lead who became a client: make the household from "
                                                          "their lead row and link it (source_lead_id)")
    p.add_argument("--lead-status", choices=list(households.LEAD_CLIENT_STATUSES),
                   help="with --from-lead: the lead's status afterwards (default app_submitted; only moves forward)")
    p.add_argument("--state")
    p.add_argument("--channel", choices=["sms", "email", "whatsapp", "phone"])
    p.add_argument("--person", action="append", help='"Full Name|relationship|role|birthday|phone|email"')
    p.add_argument("--confirmed-new", action="store_true",
                   help="the agent checked the possible matches and said these are new people, not someone "
                        "already on file")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("add-person", help="one more person in a household")
    common(p, path=True)
    p.add_argument("--name", required=True)
    for flag in ("--relationship", "--role", "--birthday", "--phone", "--email"):
        p.add_argument(flag)
    p.add_argument("--confirmed-new", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("set", help="change one field on a person")
    common(p, path=True)
    p.add_argument("--person-id", required=True)
    p.add_argument("--field", required=True)
    p.add_argument("--value", required=True)
    p.add_argument("--source", help="where it comes from (needed for state, time_zone and the purchase or inquiry date)")
    p.add_argument("--drop", help="an old phone or email the agent agreed to drop when no spare is free")
    p.add_argument("--today", help="YYYY-MM-DD, the date to save with a source")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("set-household", help="change a household field (preferred channel, next review, name)")
    common(p, path=True)
    p.add_argument("--field", required=True, choices=list(households.HOUSEHOLD_FIELDS))
    p.add_argument("--value", required=True)
    p.add_argument("--source", help="where it comes from (needed for state)")
    p.add_argument("--today", help="YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("note", help="add a dated household note, or bring an out-of-date one up to date")
    common(p, path=True)
    p.add_argument("--add", help="the new note, one plain line")
    p.add_argument("--old", help="the words of the note to change, as show printed them")
    p.add_argument("--new", help="what that note should say now")
    p.add_argument("--today", help="YYYY-MM-DD, the date on the note")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("set-policy", help="change a policy's beneficiaries in the file")
    common(p, path=True)
    p.add_argument("--policy-id", required=True)
    p.add_argument("--field", required=True, choices=["beneficiaries"])
    p.add_argument("--value", required=True, help="person_id:share:type, comma separated")
    p.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if getattr(args, "data_dir", None) is None:
        args.data_dir = args.data_dir_top
    args.json = bool(getattr(args, "json", False) or args.json_top)
    if not args.cmd:
        parser.print_help()
        return 2
    run = {"map": cmd_map, "prep": cmd_prep, "show": cmd_show, "share": cmd_share, "find": cmd_find, "consent": cmd_consent,
           "forget-plan": cmd_forget_plan, "forget": cmd_forget, "new": cmd_new, "add-person": cmd_add_person,
           "set": cmd_set, "set-household": cmd_set_household, "note": cmd_note,
           "set-policy": cmd_set_policy}[args.cmd]
    out = {"ok": False, "command": args.cmd}

    def fail(message, code, extra=None):
        out.update({"ok": False, "error": message})
        if extra:
            out.update(extra)
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(message + "\n")
        return code

    try:
        text = run(args, out)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except ValueError as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except households.NeedsQuestion as exc:
        choices = exc.choices
        msg = str(exc)
        if choices and not args.json:
            msg += "\n" + "\n".join("- %s (%s)" % (c.get("name") or "", c.get("slug") or c.get("person_id") or "")
                                    for c in choices)
        return fail(msg, 3, {"question": True, "choices": choices})
    except (Problem, households.HouseholdError) as exc:
        return fail(str(exc), 1)
    except records.UnreadableFileError as exc:
        return fail("%s %s" % (exc.reason, exc.fix), 1)
    except (OSError, TimeoutError) as exc:
        return fail("I couldn't save it (%s), so nothing changed. Check the folder isn't read-only and the file "
                    "isn't open in another program, then try again." % exc.__class__.__name__, 1)
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
