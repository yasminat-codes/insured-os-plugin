"""Record an opt-out, or screen an imported list for people who opted out.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_optout.py --phone "555-010-0123" --said "STOP"
    scripts/run scripts/cli/ios_optout.py --person-id L19999 --channel sms --source "agent said"
    scripts/run scripts/cli/ios_optout.py --name "Dana Cole" --date 2026-11-14
    scripts/run scripts/cli/ios_optout.py --said "quit"                 (only says whether it's an opt-out)
    scripts/run scripts/cli/ios_optout.py --import-csv contacts.csv --map "Phone=phone" --map "DND=dnd"
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
Add --json for machine output and --dry-run to see what would be written.

Who: --person-id, --phone, --email or --name (at least one). A person id or
name must be in the records. A phone or email that isn't in the records is
still recorded, against that phone or email, so the opt-out counts the
moment that number or address shows up. Phones and emails are cleaned first
("(215) 555-0199 x12" is 2155550199, "Ana <ana@example.com>" is
ana@example.com). A phone cell with two numbers is refused: give one at a
time. If the id, phone and email you give belong to different people,
nothing is recorded and the tool says who each one matched.

What gets written (times in UTC with a Z):
  logs/opt-outs.csv     one line for each way we know the person that fits
                        the channel: id and phone for sms, call and whatsapp,
                        id and email for email, each of the three once for
                        all (never an email on a text line, or a phone on an
                        email line)
  logs/consent-log.csv  a "revoked" line for the channel (all four for "all")
  their record          consent set to no (lead row: texts and calls,
                        status opted_out only for a stop on every channel
                        ("all"), and, for any stop but an email
                        unsubscribe, a next_step that names a channel
                        becomes "stopped: <channel>" with its date blanked;
                        household file: the channels revoked)
A stop already on file (a text STOP after "all", or the same stop twice)
writes nothing new to the logs: the tool says "Already on file" (JSON
"already": true) and only brings their record in line if it lags.

--channel (decision D10):
  all       "don't contact me at all": every message on every channel stops,
            service included. The default.
  sms       a STOP on texts: every text stops (service included), and all
            marketing and sales on every channel.
  call      "don't call me": every call stops, and all marketing everywhere.
  whatsapp  like sms, for WhatsApp.
  email     an email unsubscribe: marketing email only. Service email to a
            client still goes.
  A later "granted" line for one channel reopens that channel only.
--said TEXT: what the person said (decision D12). "yes" only when the
  message is a stop request on its own ("STOP", "stop please", "unsubscribe
  me", "stop texting me", "no me escriba más"); then it's recorded. "maybe"
  (a keyword inside a longer message, "Stop by my office tomorrow?", or a
  plain stop with no keyword, "leave me alone") and "no" record nothing:
  ask the agent, and if they say it's an opt-out, run again without --said
  and with --source "agent said".
  With --source "agent said" (the agent passing it on), a stop said in the
  third person is a "yes" and is recorded: "he asked me not to call him
  anymore", "she said to stop texting her", "they don't want calls",
  "asked to be taken off my list", "me dijo que no la llame más". Those
  words go in keyword_or_text. From any other source they're a "maybe".
  "Stop by my office" stays a "maybe" whoever passes it on.
--source: how it came in ("agent said", "inbound text", "import", "crm", ...).
--date: when they opted out (2026-11-14 or 2026-11-14T15:30); default now.
  A date alone counts as the end of that day in the agent's time zone
  (never later than now). If a
  consent line dated after it keeps a channel open, the tool says so and
  asks the agent which came first; it doesn't claim they're protected.
--now: the time to treat as now (2026-11-16T09:10:00-05:00), instead of
  this computer's clock: the record time when --date isn't given, and the
  latest --date can be. A time with no zone is read in the agent's zone.

--import-csv FILE --map COLUMN=FIELD ...: screen an export from another
tool (decision D13). Who fields: person_id, phone, email, name, first_name,
last_name. Flag fields:
  opted_out, dnd   a clear yes (yes, true, 1, x, opted out, dnd, stop, ...)
                   records an opt-out on --channel (default all)
  unsubscribed     a clear yes records an email unsubscribe (email marketing only)
  status           only clear opt-out values count (opted out, unsubscribed,
                   dnd, do not contact, stop, revoked); others are ignored
  dnc              a registry value (national, state, federal, registry,
                   both) sets their do-not-call status to it and is NOT an
                   opt-out; an internal flag (internal, yes, true, do not
                   call) marks them do-not-call and opts them out of calls
                   and texts
  Add your own values after a colon: --map "Status=status:dead - do not contact".
  Values the tool can't read are listed for the agent, never recorded.
  A record that can't be updated (the lead list open in Excel) doesn't stop
  the import: the opt-out lines are still written, the rest carry on, and the
  summary lists who needs a retry. Rows already opted out are counted, not
  written again.

Exit codes: 0 done (also "that text isn't an opt-out"), 1 something is
wrong (no folder, person not found, file can't be read, a row couldn't be
recorded), 2 bad arguments.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import identity, meetings, paths, records  # noqa: E402

CHANNEL_WORDS = {"all": "every channel (texts, calls, email and WhatsApp)", "sms": "texts", "call": "calls",
                 "email": "marketing email", "whatsapp": "WhatsApp"}
WHO_FIELDS = ("person_id", "phone", "email", "name", "first_name", "last_name")
FLAG_FIELDS = ("opted_out", "dnd", "unsubscribed", "dnc", "status")
FIELD_ALIASES = {"id": "person_id", "lead_id": "person_id", "do_not_disturb": "dnd", "unsubscribe": "unsubscribed",
                 "opt_out": "opted_out", "optout": "opted_out", "opted_out_status": "status", "full_name": "name",
                 "dnc_status": "dnc", "do_not_call": "dnc", "lead_status": "status", "contact_status": "status"}
NOT_FLAGGED = {"", "no", "n", "false", "f", "0", "none", "off", "null", "-", "clear", "subscribed", "active",
               "opted in", "opt-in", "opted_in", "opt in", "not listed", "not on dnc", "unchecked", "n/a", "na"}
YES_VALUES = {"yes", "y", "true", "t", "1", "x", "on", "checked", "opted out", "opted_out", "opt-out", "opt out",
              "optout", "unsubscribed", "dnd", "do not disturb", "do not contact", "do_not_contact", "stop", "revoked",
              "stopped"}
STATUS_STOP_VALUES = {"opted out", "opted_out", "opt-out", "opt out", "optout", "unsubscribed", "dnd",
                      "do not contact", "do_not_contact", "do-not-contact", "stop", "revoked"}
DNC_REGISTRY = {"national": "national", "federal": "national", "registry": "national", "national dnc": "national",
                "federal dnc": "national", "national registry": "national", "state": "state", "state dnc": "state",
                "both": "both"}
DNC_INTERNAL = {"internal", "yes", "y", "true", "t", "1", "x", "do not call", "do_not_call", "dnc internal",
                "internal dnc"}


class BadArgs(Exception):
    """Arguments that can't be used. The message is plain words."""


class Problem(Exception):
    """Something to fix before this can work. The message is plain words."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _find_folder(arg):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise Problem("There's no folder at %s." % target)
        if not paths.looks_like_data_folder(target):
            if paths.settings_damaged(target):
                # The opt-out still has to be saved: the logs are there and the safety checks read them.
                return target
            raise Problem("%s isn't an Insured OS folder (no Insured OS settings.json and logs folder), so I "
                          "didn't write anything there. Check the folder and try again." % target)
        return target
    found = paths.find_data_folder()
    if found is not None:
        return found
    where, source = paths.resolve_data_folder()
    if source == paths.SOURCE_SETTINGS_DAMAGED:
        return where  # settings.json is damaged, but the opt-out still has to be saved in its logs
    raise Problem(paths.missing_folder_message() or "I can't find your Insured OS folder.")


def _reply_line(data_dir, person, channels, as_of, would: bool = False) -> str:
    """One plain sentence a reply can open with, no ids: "Luis Rivera is opted out of texts as of Sun 11/22,
    10:00 am your time." Channels in words; the time in the agent's zone."""
    words = {"sms": "texts", "call": "calls", "email": "marketing email", "whatsapp": "WhatsApp"}
    chans = list(channels or [])
    if "all" in chans or set(chans) >= {"sms", "call", "email", "whatsapp"}:
        what = "everything"
    else:
        what = " and ".join(words.get(c, c) for c in chans) or "everything"
    who = _display_name(person) or "They"
    when = ""
    try:
        zone = records._zone(records.agent_zone_name(data_dir))
        t = records.to_instant(str(as_of or ""), zone)
        if t is not None:
            lt = t.astimezone(zone) if zone is not None else t
            when = " as of %s %d/%d, %d:%02d %s your time" % (lt.strftime("%a"), lt.month, lt.day,
                                                               (lt.hour % 12) or 12, lt.minute,
                                                               "am" if lt.hour < 12 else "pm")
    except (ValueError, OSError):
        when = ""
    return "%s %s opted out of %s%s." % (who, "would be" if would else "is", what, when)


def _display_name(person):
    if not person:
        return ""
    return " ".join(str(person.get(k) or "").strip() for k in ("first_name", "last_name")).strip()


def _who_words(person, ident):
    name = _display_name(person)
    pid = str((person or {}).get("person_id") or "")
    if name and pid:
        return "%s (%s)" % (name, pid)
    return name or pid or ident


def _clean_phone_arg(phone):
    phone = (phone or "").strip()
    if not phone:
        return ""
    keys = identity.phone_keys(phone)
    if len(keys) > 1:
        raise BadArgs("%s holds more than one phone number. Give one number at a time (run this once for each)."
                      % phone)
    if not keys:
        raise BadArgs("%s doesn't look like a phone number (it needs at least 10 digits)." % phone)
    return keys[0]


def _clean_email_arg(email):
    email = (email or "").strip()
    if not email:
        return ""
    keys = identity.email_keys(email)
    if len(keys) > 1:
        raise BadArgs("%s holds more than one email address. Give one at a time." % email)
    if not keys:
        raise BadArgs("%s doesn't look like an email address." % email)
    return keys[0]


def _conflict_words(found):
    parts = []
    for kind, label in (("person_id", "the id"), ("phone", "the phone"), ("email", "the email"), ("name", "the name")):
        who = found.matched.get(kind)
        if who:
            parts.append("%s matches %s" % (label, " and ".join(who)))
    return ("Those details point at different people: %s. I didn't record anything. Check which person it is "
            "and run this again with just their details." % "; ".join(parts))


def _resolve_person(data_dir, args, warnings):
    """(person dict or None, identifiers dict). Raises Problem when a given id
    or name isn't found, or when the details given belong to different people."""
    phone = _clean_phone_arg(args.phone)
    email = _clean_email_arg(args.email)
    pid = (args.person_id or "").strip()
    try:
        if pid or phone or email:
            found = identity.resolve(data_dir, person_id=pid or None, phone=phone or None, email=email or None,
                                     name=args.name or None)
            if found.conflict:
                raise Problem(_conflict_words(found))
            if pid and "person_id" in found.unmatched:
                if not (phone or email):
                    raise Problem("I couldn't find %s in your records. Give their phone number or email instead "
                                  "(--phone or --email), and I'll record it against that." % pid)
                warnings.append("I couldn't find %s in your records, so I recorded it against the phone or email "
                                "you gave too." % pid)
            person = found.record if found.found else None
            return person, {"person_id": pid, "phone": phone, "email": email}
        matches = identity.find_by_name(data_dir, args.name)
    except records.UnreadableFileError as exc:
        if pid or phone or email:
            warnings.append("I couldn't read your records to look them up (%s), so I recorded the opt-out "
                            "against what you gave me. %s" % (exc.reason, exc.fix))
            return None, {"person_id": pid, "phone": phone, "email": email}
        raise Problem("I couldn't read your records to find %s. %s %s" % (args.name, exc.reason, exc.fix))
    if not matches:
        raise Problem("I couldn't find anyone called %s in your records. Give their phone number or email "
                      "instead (--phone or --email), and I'll record it against that." % args.name)
    if len(matches) > 1:
        raise Problem("More than one person is called %s (%s). Use --person-id with the right one."
                      % (args.name, ", ".join(sorted(m.person_id for m in matches))))
    return matches[0].record, {"person_id": matches[0].person_id, "phone": "", "email": ""}


def _files_words(written):
    return " and ".join(written) if written else "the logs"


def _when_words(stamp):
    return str(stamp or "").replace("T", " ").replace("Z", " UTC")


def _local_when(data_dir, stamp):
    """A UTC log time in the agent's own time ("2026-11-12 11:59 pm your time"), so a stop dated by day
    reads as that day. UTC when their time zone isn't set."""
    zone = records._zone(records.agent_zone_name(data_dir)) if data_dir else None
    dt = records.to_instant(stamp) if stamp else None
    if dt is None:
        return _when_words(stamp)
    try:
        local = dt.astimezone(zone) if zone is not None else dt.astimezone()  # the same zone the date was read in
    except (OSError, OverflowError, ValueError):
        return _when_words(stamp)
    hour = local.strftime("%I:%M").lstrip("0")
    return "%s %s %s your time" % (local.strftime("%Y-%m-%d"), hour, "am" if local.hour < 12 else "pm")


def _value_words(key, value):
    if not str(value or "").strip():
        return "%s to blank" % key
    return "%s to %s" % (key, value)


def _and_words(parts):
    parts = list(parts)
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _profile_words(result, dry_run):
    values = result.get("profile_values") or {}
    return "%s %s in %s." % ("Would set" if dry_run else "Set",
                             _and_words(_value_words(k, values.get(k, "opted_out" if k == "status" else "no"))
                                        for k in result["profile_updated"]),
                             result["profile_file"])


def _already_lines(result, person, ident, channel, dry_run, data_dir=None):
    """The stop is already in the logs: say so, write nothing new there."""
    who = _who_words(person, ident)
    by = result["already"]
    said = str(by.get("text") or "").strip()
    lines = ["Already on file: %s's stop on %s (%s%s) already covers %s. Nothing new %s to the logs." % (
        who, _word(by.get("channel") or "all"), _local_when(data_dir, by.get("time")) if by.get("time") else "no date",
        (', "%s"' % said) if said and len(said) <= 40 else "", CHANNEL_WORDS[channel],
        "would be written" if dry_run else "was written")]
    if result["profile_updated"]:
        lines.append(_profile_words(result, dry_run)[:-1] + ", so their record matches.")
    return lines


def _summary(result, person, ident, channel, said_check, dry_run, data_dir=None):
    if result.get("already"):
        lines = _already_lines(result, person, ident, channel, dry_run, data_dir)
        if result.get("profile_error"):
            lines.append(result["profile_error"])
        return lines
    who = _who_words(person, ident)
    as_of = result["opt_out_rows"][0]["timestamp"]
    verb = "Would record" if dry_run else "Recorded"
    as_words = _local_when(data_dir, as_of)
    lines = ["%s: %s opted out of %s, as of %s." % (verb, who, CHANNEL_WORDS[channel], as_words)]
    if said_check and said_check.get("relayed"):
        lines.append('You passed on "%s", which counts as an opt-out. Those words are saved with it.' % said_check["text"])
    elif said_check:
        lines.append('They said "%s", which counts as an opt-out.' % said_check["text"])
    lines.append(records.EFFECT_WORDS[channel])
    n_opt, n_con = len(result["opt_out_rows"]), len(result["consent_rows"])
    if dry_run:
        lines.append("Would add %d line%s to logs/opt-outs.csv and %d \"revoked\" line%s to logs/consent-log.csv."
                     % (n_opt, "" if n_opt == 1 else "s", n_con, "" if n_con == 1 else "s"))
    else:
        lines.append("Saved %d opt-out line%s and %d \"revoked\" consent line%s in %s." % (
            n_opt, "" if n_opt == 1 else "s", n_con, "" if n_con == 1 else "s", _files_words(result["written_to"])))
    if result["profile_updated"]:
        lines.append(_profile_words(result, dry_run))
    elif not person:
        lines.append("They aren't in your records yet, so the opt-out is saved against %s. It counts as soon "
                     "as that shows up." % ", ".join(result["keys"]))
    if result.get("profile_error"):
        lines.append(result["profile_error"])
    if result.get("later_grants"):
        later = "; ".join("%s consent on %s (%s)" % (_word(g["channel"]), g["time"].replace("T", " ").replace("Z", " UTC"),
                                                     g["source"] or "no source") for g in result["later_grants"])
        lines.append("Heads up: your records have newer consent than this opt-out: %s. By the records, that "
                     "channel is open again. Ask the agent which came first. If the opt-out was the later one, "
                     "run this again without --date so it's dated now." % later)
    if not dry_run:
        if result.get("protected"):
            lines.append("Insured OS won't send them what this stops unless they opt back in on that channel.")
        else:
            still = [c for c, ok in (result.get("verified") or {}).items() if not ok]
            lines.append("They are NOT protected yet on %s: the records still let messages through there. "
                         "Tell the agent before anything goes to them." % ", ".join(_word(c) for c in still))
    return lines


def _word(ch):
    return {"sms": "texts", "call": "calls", "email": "email", "whatsapp": "WhatsApp", "all": "every channel"}.get(ch, ch)


def _pending_warning(result):
    pending = [w for w in result.get("written_to") or [] if w.endswith(".pending.csv")]
    if not pending:
        return None
    return ("A log was open in another program or its first line was damaged, so I saved this in %s instead. "
            "The safety checks read that file too, so the opt-out counts now. Close the log in Excel and say "
            "'run a system check' when you can." % ", ".join(pending))


# What to do with a message that might be a stop request (decision D12). The agent decides; the
# words don't have to stop the conversation when they plainly mean something else.
MAYBE_ADVICE = ("This might be a stop request. If it is, ask the agent to confirm; if the words plainly mean "
                "something else (a visit, a different number), carry on.")


def _stop_question(said, named):
    """The one stop question (decision D58): everything first and recommended, then the channels the words name,
    then something else, then not a stop."""
    named = [c for c in (named or []) if c in CHANNEL_WORDS and c != "all"]
    opts = ["Stop everything (Recommended)"]
    if named:
        opts.append("Stop %s only" % " and ".join({"call": "calls", "sms": "texts", "email": "email",
                                                   "whatsapp": "WhatsApp"}[c] for c in named))
    opts += ["Something else (I'll tell you)", "Not a stop"]
    return {"header": "Which stop", "question": "They said: \"%s\". Which should I stop?" % said, "options": opts}


def _from_agent(source) -> bool:
    """Did the agent pass this on ("agent said", "the agent told me")? Then a stop said in the third person
    ("he asked me not to call him anymore") counts."""
    src = " ".join(str(source or "").lower().split())
    return bool(re.search(r"\bagent\b", src)) and "inbound" not in src


def run_person(args, out):
    warnings = []
    said_check = None
    relayed = _from_agent(args.source)
    if args.said is not None:
        verdict = records.optout_verdict(args.said, records.optout_keywords(None), relayed=relayed)
        said_check = {"text": args.said, "opt_out": verdict["opt_out"], "matched": verdict["matched"],
                      "relayed": bool(verdict.get("relayed"))}
    has_who = any((args.person_id, args.phone, args.email, args.name))
    if not has_who:
        if said_check is None:
            raise BadArgs("Say who opted out: --person-id, --phone, --email or --name. Or use --said alone "
                          "to check a message, or --import-csv to screen a list.")
        out.update({"ok": True, "mode": "text", "recorded": False, "said": said_check,
                    "needs_agent": said_check["opt_out"] == "maybe"})
        if said_check["opt_out"] == "yes":
            out["message"] = ('"%s" is an opt-out. Record it with --phone, --email, --person-id or --name '
                              'and --said.' % args.said)
        elif said_check["opt_out"] == "maybe":
            out["message"] = ('"%s" has "%s" in it. %s'
                              % (args.said, said_check["matched"], MAYBE_ADVICE))
        else:
            out["message"] = '"%s" isn\'t an opt-out.' % args.said
        return [out["message"]]

    data_dir = _find_folder(args.data_dir)
    out["data_dir"] = str(data_dir)
    if said_check is not None:
        said_check = dict(said_check)
        verdict = records.optout_verdict(args.said, records.optout_keywords(data_dir), relayed=relayed)
        said_check.update({"opt_out": verdict["opt_out"], "matched": verdict["matched"],
                           "relayed": bool(verdict.get("relayed"))})
        out["said"] = said_check
        if relayed and records.note_stop(args.said)["outcome"] != "keyword":
            # Decision D58: the agent passing on a stop. An everything-stop is recorded on every channel; any other
            # stop word is a question first (nothing written), then exactly the agent's pick, --agent-confirmed.
            ns = records.note_stop(args.said)
            said_check.update({"reading": ns["outcome"], "named": ns["channels"]})
            if ns["outcome"] == "everything":
                verdict = dict(verdict, opt_out="yes")
                said_check["opt_out"] = "yes"
                args.channel = "all"
            elif ns["outcome"] == "ask" and (getattr(args, "agent_confirmed", False) or (
                    args.channel == "all" and getattr(args, "channel_given", False))):
                # The agent's pick, or every channel (wider than said is never a hole; compliance-guard's rule for
                # unclear words, "every channel when it isn't clear").
                verdict = dict(verdict, opt_out="yes")
                said_check.update({"opt_out": "yes", "agent_confirmed": True})
            elif ns["outcome"] == "ask":
                first = ""
                try:
                    who, _ = _resolve_person(data_dir, args, [])
                    first = (_display_name(who) or "").split(" ")[0]
                except Exception:  # noqa: BLE001  two people with that name: the question still comes first
                    first = ""
                out.update({"ok": True, "mode": "person", "recorded": False, "needs_agent": True, "result": "ask",
                            "hold_line": meetings.hold_line(first, ns["channels"]),
                            "question": _stop_question(args.said, ns["channels"]),
                            "message": "Nothing was recorded: these words may be a stop. Ask the agent this question "
                                       "first. On a stop, run this again with the channel they pick and "
                                       "--agent-confirmed; on \"Not a stop\", record nothing."})
                return [out["message"]]
            else:
                verdict = dict(verdict, opt_out="no")
            said_check["d58"] = True
        if verdict["opt_out"] == "maybe" and getattr(args, "agent_confirmed", False):
            # The agent was asked "is this a stop?" and said yes: record it with their words kept on the row.
            said_check["opt_out"] = "yes"
            said_check["agent_confirmed"] = True
            verdict = dict(verdict, opt_out="yes")
        if verdict["opt_out"] != "yes":
            out.update({"ok": True, "mode": "person", "recorded": False,
                        "needs_agent": verdict["opt_out"] == "maybe"})
            if verdict["opt_out"] == "maybe":
                out["result"] = "ask"
                out["question"] = {"header": "A stop?", "question": "They said: \"%s\". Is that a stop?" % args.said,
                                   "options": ["Yes, stop everything (Recommended)",
                                               "Yes, but something else (I'll tell you)", "No, it isn't a stop"]}
            if verdict["opt_out"] == "maybe" and records._relayed_stop(args.said) and not relayed:
                out["message"] = ('"%s" passes on a stop ("%s"), so I didn\'t record anything yet. If it\'s the agent '
                                  'telling you what the person said, run this again with the same --said and '
                                  '--source "agent said": it counts then, and their words are saved with it.'
                                  % (args.said, verdict["matched"]))
            elif verdict["opt_out"] == "maybe":
                out["message"] = ('"%s" has "%s" in it, so I didn\'t record anything yet. %s '
                                  'If the agent says it is one, run this again without --said and with '
                                  '--source "agent said".' % (args.said, verdict["matched"], MAYBE_ADVICE))
            else:
                out["message"] = ('"%s" isn\'t an opt-out, so I didn\'t record anything. If the agent says it '
                                  'is one, run this again without --said and with --source "agent said".'
                                  % args.said)
            return [out["message"]]

    person, ident = _resolve_person(data_dir, args, warnings)
    # Every channel the person's words name counts, not only the one passed: "he asked me not to call or text
    # him again" with --channel call records calls and texts; "calls, texts, anything" records all.
    extra = []
    if args.said and said_check and said_check.get("opt_out") == "yes" and not said_check.get("d58"):
        reading = records.stop_reading(args.said)
        out["words_read"] = {"certain": reading["certain"], "named": reading["channels"]}
        named = reading["channels"]
        inbound = "inbound" in str(args.source or "").lower()
        widest = args.channel == "all" or (inbound and reading.get("recommend") == ["all"])
        if not reading["certain"] and widest:
            # Unsure words, but recorded on every channel (passed as all, or an inbound stop read as everything):
            # nothing narrower than they said, so no question is needed.
            args.channel = "all"
        elif not reading["certain"] and not getattr(args, "agent_confirmed", False):
            # Not a certain stop: nothing is written. The tool hands back the one question to ask first;
            # after the agent picks, run it again with the channel they picked and --agent-confirmed.
            words_for = {"call": "calls", "sms": "texts", "email": "email", "whatsapp": "WhatsApp"}
            named = [c for c in reading["channels"] if c != "all"]
            opts = ["Stop everything (Recommended)", "Something else (I'll tell you)"]
            out.update({"ok": True, "mode": "person", "recorded": False, "needs_agent": True, "result": "ask",
                        "question": {"header": "Which stop", "options": opts,
                                     "question": "They said: \"%s\". Which should I stop?" % args.said},
                        "message": "Nothing was recorded: their words don't say for sure which channels to stop. "
                                   "Ask the agent, then run this again with the channel they pick and "
                                   "--agent-confirmed."})
            return [out["message"]]
        if reading["certain"] and named and "all" not in named and args.channel != "all" \
                and args.channel not in named and inbound:
            # A text that says "stop calling me": the stop is what the words name, recorded, and said so.
            warnings.append("Their message came in by %s but stops %s, so that's what is recorded."
                            % ({"sms": "text", "call": "phone", "email": "email", "whatsapp": "WhatsApp"}.get(
                                args.channel, args.channel), " and ".join(CHANNEL_WORDS[c] for c in named)))
            args.channel = named[0]
        if reading["certain"] and named and "all" not in named and args.channel != "all" \
                and args.channel not in named:
            raise BadArgs("Their words stop %s, not %s. Record the channel their words name (or ask the agent)."
                          % (" and ".join(CHANNEL_WORDS[c] for c in named), CHANNEL_WORDS[args.channel]))
        if reading["certain"] and args.channel != "all":
            if "all" in named:
                args.channel = "all"
            else:
                extra = [c for c in named if c != args.channel]
        # Not certain (a preferred channel named, or a part outside the stop): only the channel passed is
        # recorded, the one the agent picked; nothing more on a guess.
    try:
        result = records.record_opt_out(
            data_dir, person=person, person_id=ident["person_id"] or None, phone=ident["phone"] or None,
            email=ident["email"] or None, channel=args.channel, text=args.said or "",
            source=args.source or ("inbound text" if args.said else "agent said"), when=args.date,
            dry_run=args.dry_run, now=args.now)
    except ValueError as exc:
        raise BadArgs(str(exc))
    warn = _pending_warning(result)
    if warn:
        warnings.append(warn)
    if result.get("read_problem"):
        warnings.append("The opt-out is saved. One of the logs can't be read right now, so Insured OS holds every "
                        "send until it's fixed: %s" % result["read_problem"])
    ident_words = ident["phone"] or ident["email"] or ident["person_id"]
    lines = _summary(result, person, ident_words, args.channel, said_check, args.dry_run, data_dir)
    also = []
    for ch in extra:
        try:
            more = records.record_opt_out(
                data_dir, person=person, person_id=ident["person_id"] or None, phone=ident["phone"] or None,
                email=ident["email"] or None, channel=ch, text=args.said or "",
                source=args.source or ("inbound text" if args.said else "agent said"), when=args.date,
                dry_run=args.dry_run, now=args.now)
        except ValueError as exc:
            raise BadArgs(str(exc))
        also.append({"channel": ch, "opt_out_rows": more["opt_out_rows"], "consent_rows": more["consent_rows"],
                     "already": bool(more.get("already")), "protected": bool(more.get("protected"))})
        lines.append("Their words name %s too, so that's %s as well. %s" % (
            CHANNEL_WORDS[ch], "already on file" if more.get("already") else (
                "would be recorded" if args.dry_run else "recorded"), records.EFFECT_WORDS[ch]))
        if not args.dry_run and not more.get("protected") and not more.get("already"):
            result["protected"] = False
    already = result.get("already")
    out.update({
        "ok": True, "mode": "person", "recorded": not args.dry_run and not already,
        "already": bool(already), "already_on_file": already or None,
        "person": {"found": person is not None, "person_id": str((person or {}).get("person_id") or ident["person_id"]),
                   "name": _display_name(person), "record": result["profile_file"] or None},
        "channel": args.channel,
        "channels": records.channels_for(args.channel) + [a["channel"] for a in also
                                                          if a["channel"] not in records.channels_for(args.channel)],
        "also_recorded": also,
        "as_of": (already or {}).get("time") if already else result["opt_out_rows"][0]["timestamp"],
        "opt_out_rows": result["opt_out_rows"], "consent_rows": result["consent_rows"],
        "profile_updated": result["profile_updated"], "profile_values": result.get("profile_values") or {},
        "profile_error": result.get("profile_error") or "",
        "written_to": result["written_to"], "later_grants": result.get("later_grants") or [],
        "needs_agent": bool(result.get("later_grants")) or (not args.dry_run and not result.get("protected")),
        "warnings": warnings, "message": " ".join(lines),
    })
    out["reply_line"] = _reply_line(data_dir, person, out["channels"], out["as_of"], would=args.dry_run)
    # The reply's first line, word for word: built from what's on file after recording (meetings.first_line).
    pid_now = out["person"]["person_id"]
    if pid_now:
        try:
            out["first_line"] = meetings.first_line(data_dir, pid_now, _display_name(person) or pid_now,
                                                    as_of=out["as_of"] or "", would=args.dry_run,
                                                    channels=out["channels"] if args.dry_run else None)
        except records.UnreadableFileError:
            # A log can't be read (the stop went to the overflow file): say what was recorded, from this run.
            out["first_line"] = meetings.first_line(data_dir, pid_now, _display_name(person) or pid_now,
                                                    as_of=out["as_of"] or "", would=args.dry_run,
                                                    channels=out["channels"])
    if not args.dry_run:
        out["protected"] = bool(result.get("protected"))
        out["verified"] = result.get("verified") or {}
    return lines + warnings


# ---------------------------------------------------------------- import screening


def _parse_maps(items, header):
    by_lower = {h.strip().lower(): h for h in header}
    mapping, extra_values = {}, {}
    for item in items:
        if "=" not in item:
            raise BadArgs("--map needs COLUMN=FIELD, for example --map \"DND=dnd\".")
        col, field = item.split("=", 1)
        values = []
        if ":" in field:
            field, vals = field.split(":", 1)
            values = [" ".join(v.strip().lower().split()) for v in vals.split(",") if v.strip()]
        col, field = col.strip(), field.strip().lower().replace(" ", "_").replace("-", "_")
        field = FIELD_ALIASES.get(field, field)
        if field not in WHO_FIELDS + FLAG_FIELDS:
            raise BadArgs("%s isn't a field I know. Use one of: %s." % (field, ", ".join(WHO_FIELDS + FLAG_FIELDS)))
        if values and field not in FLAG_FIELDS:
            raise BadArgs("Only flag fields take a list of values (%s)." % ", ".join(FLAG_FIELDS))
        real = by_lower.get(col.lower())
        if real is None:
            raise BadArgs("The file has no column called %s. Its columns are: %s." % (col, ", ".join(header)))
        mapping.setdefault(field, []).append(real)
        if values:
            extra_values.setdefault(real, set()).update(values)
    if not any(f in mapping for f in FLAG_FIELDS):
        raise BadArgs("Map at least one flag column: opted_out, dnd, unsubscribed, status or dnc.")
    if not any(f in mapping for f in WHO_FIELDS):
        raise BadArgs("Map at least one column that says who: person_id, phone, email or name.")
    return mapping, extra_values


def _norm_value(value):
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def _read_flags(row, mapping, extra_values, channel):
    """What a row's flag columns say: (opt-out channels, dnc registry value, internal dnc, unclear notes, why)."""
    chans, unclear, why = [], [], []
    registry = ""
    internal = False
    for field in FLAG_FIELDS:
        for col in mapping.get(field, []):
            raw = (row.get(col) or "").strip()
            v = _norm_value(raw)
            if v in {_norm_value(x) for x in NOT_FLAGGED}:
                continue
            custom = v in {_norm_value(x) for x in extra_values.get(col, ())}
            if field == "dnc":
                if v in DNC_REGISTRY and not custom:
                    registry = identity.stricter_dnc([registry, DNC_REGISTRY[v]])
                    why.append("%s=%s" % (col, raw))
                elif custom or v in {_norm_value(x) for x in DNC_INTERNAL}:
                    internal = True
                    chans.extend(["call", "sms"])
                    why.append("%s=%s" % (col, raw))
                else:
                    unclear.append("%s=%s" % (col, raw))
                continue
            if field == "status":
                ok = custom or v in {_norm_value(x) for x in STATUS_STOP_VALUES}
                if not ok:
                    unclear.append("%s=%s" % (col, raw))
                    continue
                chans.append("email" if v == "unsubscribed" and not custom else channel)
                why.append("%s=%s" % (col, raw))
                continue
            ok = custom or v in {_norm_value(x) for x in YES_VALUES}
            if not ok:
                unclear.append("%s=%s" % (col, raw))
                continue
            chans.append("email" if field == "unsubscribed" else channel)
            why.append("%s=%s" % (col, raw))
    out = []
    for c in chans:
        if c not in out:
            out.append(c)
    if "all" in out:
        out = ["all"]
    return out, registry, internal, unclear, why


def _already(data_dir, person, keys, chans):
    """True when the logs already stop everything asked for, for this person."""
    try:
        who = records.person_for(data_dir, person, person_id=keys.get("person_id") or None,
                                 phone=keys.get("phone") or None, email=keys.get("email") or None)
        return records.stops_on_file(data_dir, who, chans) is not None
    except records.UnreadableFileError:
        return False  # can't tell: record it again, which is the safe side


def run_import(args, out):
    if any((args.person_id, args.phone, args.email, args.name, args.said)):
        raise BadArgs("--import-csv works on its own. Leave out --person-id, --phone, --email, --name and --said.")
    if not args.map:
        raise BadArgs("--import-csv needs --map for each column you want used, for example "
                      "--map \"Phone=phone\" --map \"DND=dnd\".")
    src = Path(args.import_csv).expanduser()
    if not src.is_file():
        raise Problem("There's no file at %s." % src)
    try:
        text = records._decode(records._read_bytes(src), src)
    except records.UnreadableFileError as exc:
        raise Problem("%s %s" % (exc.reason, exc.fix))
    lines = text.splitlines(True)
    start = 0
    while start < len(lines) and records._blank(lines[start]):
        start += 1
    if start >= len(lines):
        raise Problem("%s is empty." % src.name)
    header = records._header_cells(lines[start], records._sniff_delimiter(lines[start]))
    mapping, extra_values = _parse_maps(args.map, header)
    rows = records._parse_csv_text(text, src, None)

    data_dir = _find_folder(args.data_dir)
    out["data_dir"] = str(data_dir)
    records.channels_for(args.channel)
    try:
        everyone = identity.people(data_dir)
    except records.UnreadableFileError as exc:
        raise Problem("I couldn't read your records to match the list. %s %s" % (exc.reason, exc.fix))

    def first(row, field):
        for col in mapping.get(field, []):
            v = (row.get(col) or "").strip()
            if v:
                return v
        return ""

    def match(pid, phone, email, name):
        if pid:
            hit = [p for p in everyone if pid in p.ids]
            if hit:
                return hit[0]
        if phone or email:
            hit = [p for p in everyone if (phone and phone in p.phones) or (email and email in p.emails)]
            if len(hit) > 1 and name:
                named = [p for p in hit if any(identity.name_key(r["name"]) == identity.name_key(name)
                                               for r in p.records)]
                hit = named or hit
            if hit:
                return hit[0]
        if name and not (pid or phone or email):
            hit = [p for p in everyone if any(identity.name_key(r["name"]) == identity.name_key(name)
                                              for r in p.records)]
            if len(hit) == 1:
                return hit[0]
        return None

    report, warnings = [], []
    counts = {"flagged": 0, "recorded": 0, "already": 0, "skipped": 0, "dnc_marked": 0, "dnc_listed": 0,
              "unclear": 0, "retry": 0, "failed": 0}
    done = set()
    for n, row in enumerate(rows, start=2):
        chans, registry, internal, unclear, why = _read_flags(row, mapping, extra_values, args.channel)
        pid, phone_raw, email_raw = first(row, "person_id"), first(row, "phone"), first(row, "email")
        name = first(row, "name") or " ".join(x for x in (first(row, "first_name"), first(row, "last_name")) if x)
        phone, email = identity.phone_key(phone_raw), identity.email_key(email_raw)
        if unclear and not (chans or registry):
            counts["unclear"] += 1
            report.append({"row": n, "status": "unclear", "why": ", ".join(unclear), "name": name, "person_id": pid,
                           "phone": phone, "email": email,
                           "reason": "I can't tell what this value means, so I didn't record anything"})
            continue
        if not (chans or registry):
            continue
        counts["flagged"] += 1
        found = match(pid, phone, email, name)
        person = found.record if found is not None else None
        entry = {"row": n, "why": ", ".join(why), "name": name or _display_name(person),
                 "person_id": str((person or {}).get("person_id") or pid), "phone": phone, "email": email,
                 "channels": chans}
        if unclear:
            entry["unclear"] = ", ".join(unclear)
        if person is None and not (pid or phone or email):
            entry.update({"status": "skipped", "reason": "no person id, phone or email, and the name didn't match "
                                                         "exactly one person in your records"})
            counts["skipped"] += 1
            report.append(entry)
            continue
        dnc_value = "internal" if internal else registry
        if dnc_value:
            if person is None:
                entry["dnc_status_set"] = False
                if not chans:
                    entry.update({"status": "skipped", "reason": "on a do-not-call registry, but not in your "
                                                                 "records, so there's nothing to mark"})
                    counts["skipped"] += 1
                    report.append(entry)
                    continue
            else:
                try:
                    entry["dnc_status_set"] = bool(records.set_dnc_status(data_dir, person, dnc_value,
                                                                          dry_run=args.dry_run))
                except (OSError, TimeoutError, records.UnreadableFileError) as exc:
                    entry["dnc_status_set"] = False
                    entry["retry"] = "couldn't mark do-not-call in their record (%s)" % exc.__class__.__name__
                if entry["dnc_status_set"]:
                    if internal:
                        counts["dnc_marked"] += 1
                    else:
                        counts["dnc_listed"] += 1
            if not chans:
                entry["status"] = ("would mark" if args.dry_run else "marked") if entry.get("dnc_status_set") else \
                    ("retry" if entry.get("retry") else "already")
                if entry["status"] == "retry":
                    counts["retry"] += 1
                report.append(entry)
                continue
        keys = {"person_id": pid, "phone": phone, "email": email}
        row_keys = [k for k in (str((person or {}).get("person_id") or pid), phone, email) if k]
        if any((k, c) in done for k in row_keys for c in chans) or _already(data_dir, person, keys, chans):
            entry["status"] = "already"
            counts["already"] += 1
            report.append(entry)
            continue
        try:
            result = records.record_opt_out(data_dir, person=person, person_id=pid or None, phone=phone or None,
                                            email=email or None, channel=chans,
                                            text="import: " + entry["why"], source=args.source or "import",
                                            when=args.date, dry_run=args.dry_run, now=args.now)
        except ValueError as exc:
            entry.update({"status": "skipped", "reason": str(exc)})
            counts["skipped"] += 1
            report.append(entry)
            continue
        except (OSError, TimeoutError, records.UnreadableFileError) as exc:
            entry.update({"status": "failed", "reason": "couldn't save the opt-out (%s)" % (
                getattr(exc, "reason", "") or exc.__class__.__name__)})
            counts["failed"] += 1
            report.append(entry)
            continue
        done.update((k, c) for k in result["keys"] for c in chans)
        if result.get("already"):
            entry["status"] = "already"
            counts["already"] += 1
            report.append(entry)
            continue
        warn = _pending_warning(result)
        if warn and warn not in warnings:
            warnings.append(warn)
        entry["status"] = "would record" if args.dry_run else "recorded"
        if result.get("profile_error"):
            entry["retry"] = "the opt-out is saved, but their record wasn't updated (file open in another program)"
        if entry.get("retry"):
            counts["retry"] += 1
        counts["recorded"] += 1
        report.append(entry)

    verb = "would be recorded" if args.dry_run else "recorded"
    msg = ("Checked %d row%s in %s. %d flagged: %d %s, %d already opted out, %d skipped." % (
        len(rows), "" if len(rows) == 1 else "s", src.name, counts["flagged"], counts["recorded"], verb,
        counts["already"], counts["skipped"]))
    if counts["dnc_marked"]:
        msg += " %s %d %s as do-not-call on your own list." % (
            "Would mark" if args.dry_run else "Marked", counts["dnc_marked"],
            "person" if counts["dnc_marked"] == 1 else "people")
    if counts["dnc_listed"]:
        msg += (" %s %d %s as on a Do Not Call registry. That isn't an opt-out: calls to clients and people "
                "who asked about coverage can still go." % ("Would note" if args.dry_run else "Noted",
                                                            counts["dnc_listed"],
                                                            "person" if counts["dnc_listed"] == 1 else "people"))
    if counts["unclear"]:
        msg += " %d row%s had a value I couldn't read as an opt-out; they're listed below for the agent." % (
            counts["unclear"], "" if counts["unclear"] == 1 else "s")
    too_many = counts["flagged"] > 5 and counts["flagged"] * 10 > len(rows)
    if too_many and args.dry_run:
        msg += (" That's %d of %d rows. If that's more than the agent expects, check the column mapping before "
                "recording anything." % (counts["flagged"], len(rows)))
    if counts["retry"]:
        msg += " %d need%s a retry once the file is closed: %s." % (
            counts["retry"], "s" if counts["retry"] == 1 else "", ", ".join(
                (e["name"] or e["person_id"] or e["phone"] or e["email"]) for e in report if e.get("retry")))
    if counts["failed"]:
        msg += " %d couldn't be saved at all, so they are NOT protected yet: %s. Tell the agent right away." % (
            counts["failed"], ", ".join((e["name"] or e["person_id"] or e["phone"] or e["email"])
                                        for e in report if e["status"] == "failed"))
    out.update({"ok": counts["failed"] == 0, "mode": "import", "recorded": counts["recorded"] if not args.dry_run else 0,
                "file": str(src), "rows": len(rows), "flagged": counts["flagged"],
                "would_record": counts["recorded"] if args.dry_run else 0,
                "already": counts["already"], "skipped": counts["skipped"], "dnc_marked": counts["dnc_marked"],
                "dnc_listed": counts["dnc_listed"], "unclear": counts["unclear"], "retry": counts["retry"],
                "failed": counts["failed"], "check_mapping": too_many, "channel": args.channel,
                "people": report, "warnings": warnings, "message": msg})
    lines = [msg]
    for e in report:
        if e["status"] in ("skipped", "failed", "unclear"):
            lines.append("  Row %d %s (%s): %s" % (e["row"], e["status"], e["why"], e["reason"]))
    return lines + warnings


def main(argv=None) -> int:
    parser = _Parser(description="Record an opt-out, or screen an imported list for opt-outs.")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--person-id", help="their person or lead id (must be in your records)")
    parser.add_argument("--phone", help="their phone number")
    parser.add_argument("--email", help="their email address")
    parser.add_argument("--name", help="their full name (must match exactly one person in your records)")
    parser.add_argument("--channel", default="all", choices=list(records.OPT_OUT_CHANNELS),
                        help="which channel they opted out of (default all)")
    parser.add_argument("--source", help='how it came in: "agent said", "inbound text", "import", "crm", ...')
    parser.add_argument("--said", help="what they said; checked against the opt-out words")
    parser.add_argument("--date", help="when they opted out (2026-11-14 or 2026-11-14T15:30); default now")
    parser.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00): the record time when "
                                      "--date isn't given, and the latest --date can be")
    parser.add_argument("--import-csv", help="screen this exported CSV for people who opted out")
    parser.add_argument("--map", action="append", default=[], metavar="COLUMN=FIELD",
                        help="with --import-csv: which column holds which field (repeat)")
    parser.add_argument("--rekey", action="store_true",
                        help="with --person-id: write every stop on file about them again under each phone and email "
                             "they have (same time and words), before their household file is removed")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")
    parser.add_argument("--classify", action="store_true",
                        help="with --said: only say whether the words are a certain stop and on which channels "
                             "(or the question to ask); writes nothing")
    parser.add_argument("--agent-confirmed", action="store_true",
                        help="the agent said yes to \"is this a stop?\" for words that may be one: record it with "
                             "their words (--said) kept")
    args = parser.parse_args(argv)
    raw_args = list(sys.argv[1:] if argv is None else argv)
    args.channel_given = any(a == "--channel" or a.startswith("--channel=") for a in raw_args)

    out = {"ok": False, "dry_run": bool(args.dry_run)}
    if args.classify:
        if not args.said:
            sys.stderr.write("That didn't work: --classify needs --said.\n")
            return 2
        if _from_agent(args.source or "agent said") and records.note_stop(args.said)["outcome"] != "keyword":
            ns = records.note_stop(args.said)
            certain = ns["outcome"] == "everything"
            out.update({"ok": True, "mode": "classify", "recorded": False,
                        "opt_out": {"everything": "yes", "ask": "maybe", "no": "no"}[ns["outcome"]],
                        "certain": certain, "channels": ["all"] if certain else [], "recommend": ["all"],
                        "named": [c for c in ns["channels"] if c != "all"]})
            if ns["outcome"] == "ask":
                out["question"] = _stop_question(args.said, ns["channels"])
                first = ""
                if any((args.person_id, args.phone, args.email, args.name)):
                    try:  # reading the name only; nothing is written
                        who, _ = _resolve_person(_find_folder(args.data_dir), args, [])
                        first = (_display_name(who) or "").split(" ")[0]
                    except Exception:  # noqa: BLE001
                        first = ""
                out["hold_line"] = meetings.hold_line(first, ns["channels"])
            out["message"] = {"everything": "A certain stop on everything: record it now with --channel all.",
                              "ask": "May be a stop: ask the agent this question first; record nothing before the "
                                     "answer, then record their pick with --agent-confirmed.",
                              "no": "Not a stop."}[ns["outcome"]]
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        verdict = records.optout_verdict(args.said, records.optout_keywords(None), relayed=False)
        reading = records.stop_reading(args.said)
        certain = verdict["opt_out"] == "yes" and reading["certain"]
        out.update({"ok": True, "mode": "classify", "recorded": False, "opt_out": verdict["opt_out"],
                    "certain": certain, "channels": reading["channels"] if certain else [],
                    "recommend": reading.get("recommend") or reading["channels"],
                    "message": ("A certain stop on %s: record it now." % (", ".join(reading["channels"]) or
                                                                         "the channel it came in on"))
                    if certain else ("Not a certain stop: ask the agent first." if verdict["opt_out"] != "no"
                                     else "Not a stop.")})
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if args.rekey:
        if not args.person_id or args.import_csv:
            sys.stderr.write("That didn't work: --rekey goes with --person-id only.\n")
            return 2
        try:
            data_dir = _find_folder(args.data_dir)
            res = records.rekey_stops(data_dir, person_id=args.person_id, now=args.now, dry_run=args.dry_run)
        except (ValueError, Problem) as exc:
            sys.stderr.write("%s\n" % exc)
            return 1
        out.update({"ok": True, "mode": "rekey", "rows": res["rows"], "written_to": res["written_to"]})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print("%s %d line%s, so every stop on file for %s also sits under each of their numbers and emails."
                  % ("Would add" if args.dry_run else "Added", len(res["rows"]), "" if len(res["rows"]) == 1 else "s",
                     args.person_id))
        return 0
    try:
        records.parse_now(args.now)
    except ValueError as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    try:
        lines = run_import(args, out) if args.import_csv else run_person(args, out)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except Problem as exc:
        out.update({"ok": False, "error": str(exc)})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(str(exc) + "\n")
        return 1
    except records.UnreadableFileError as exc:
        out.update({"ok": False, "error": "%s %s" % (exc.reason, exc.fix)})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(out["error"] + "\n")
        return 1
    except (OSError, TimeoutError) as exc:
        out.update({"ok": False, "error": "I couldn't save the opt-out (%s), so it is NOT recorded. Check the folder "
                                          "isn't read-only, and tell the agent right away so nobody messages this "
                                          "person." % exc.__class__.__name__})
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            sys.stderr.write(out["error"] + "\n")
        return 1
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0 if out.get("ok", True) else 1


def _quiet_main() -> int:
    """main(), but a reader that stops early (--json piped into head) ends the run quietly.
    Whatever was recorded is already saved by then."""
    try:
        code = main()
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        try:
            # Point stdout at nothing so Python's own flush at exit doesn't complain a second time.
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        return 0


if __name__ == "__main__":
    sys.exit(_quiet_main())
