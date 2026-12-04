"""Run a compliance check from JSON and print the result as JSON.

    scripts/run scripts/cli/ios_check.py [--data-dir DIR | --no-data] [--approve [--ack-warnings]]
                                         [--dry-run] [--application] [--item JSON | --input FILE [--empty-after]]
                                         [--now ISO] [--text-from SAVED_FILE]

The item (or, with --application, the case) is read from stdin unless --item
or --input is given. --text-from takes the item's text, word for word, from a
saved file in the data folder (everything below its frontmatter; an email
draft's subject too), so a recheck of a saved draft, page or ad checks exactly
the saved file and never a hand-copied extract. The result always goes to stdout as JSON and the exit
code is always 0; the answer is in "result". Anything that goes wrong
(bad JSON, a crash) comes back as a blocked result with a plain reason, so a
send is never waved through by accident.

--approve records a pass the send hook can find (logs/approvals.jsonl) when
the result is pass, fixed or warn. Fixed always means clean: every problem
was fixed and the fixed version checked again and came back pass. For fixed,
the rewritten text is what gets approved. When some things were fixed but a
warning is still open, the result is warn: the fixes come back in
suggested_text (and suggested_subject, suggested_fields), with the open
warning codes in open_warnings, and approving it approves that fixed text.
A warn is recorded only with --ack-warnings, which the skill passes after
the agent has read the warnings and said go ahead.

A person named only by person_id (or name) is looked up in the records, and
the pass is kept under the key the send hook will work out: their phone
for texts, WhatsApp and calls, their email for email. If that contact isn't
on record, nothing is recorded and "why" says what's missing.

A pass approves the words (and, for an email, the subject). The send hook
runs the full check again at the real moment of sending, or for the schedule
time the send tool carries, and that recheck decides whether it can go now:
hours, the call cap, opt-outs, consent and Do Not Call. The pass keeps the
checked item (without its words) for that recheck, with any settings the
check fixed.

An item with a send_at in the future gets a scheduled pass: it lasts until
30 minutes after the send time instead of 30 minutes from now.

A text or WhatsApp approved here is one Claude will send through a tool (a
text from the agent's own phone needs no approval), so the pass keeps it as
a CRM send (send_via "crm"), and the send hook always checks it that way.
When the item didn't say so and the CRM check finds a problem (say, the
texting number isn't registered for business texting), the approval comes
back with "tool_send_ok": false and a note saying the send would be stopped.

--now pretends it's that time for the check (tests and evals). The
compliance log's "timestamp" is always the real clock (UTC with a Z).
"checked_for" is the time the check was for: the planned send time
(send_at) when there is one, else the --now time, else the real time, ISO
with a zone offset. A pass approved with --now approves the words only; the
send hook checks the send again for the real time when it goes out. Logs
are add-only: an older compliance log without the checked_for column keeps
its header, and its new lines follow the old seven columns.

"item_ref" in the log names the item: item_ref or draft_path when the item
carries one, else the person or template, else (for a post, ad, page or
LinkedIn draft) the channel and a short fingerprint of the words, like
"linkedin-3f2a9c1b".

A blocked message to one person, and an application check that names the
client (person_id, household_id, phone or email), also carry
"contact_routes": each channel the agent can reach them on by hand, with a
plain reason, and a summary line to quote. When a state's call cap is used
up (Florida: 3 sales calls, texts and voicemails in any 24 hours), every
channel it counts (calls, texts, voicemails, and WhatsApp as a text) comes
back "allowed": false with "earliest", the first time it clears in their
local time; email isn't capped. An application check treats the person as a
sales contact: no sales call into a state the agent isn't licensed in, and a
lead is called a lead, not a client.

A blocked suggestion is "suggested_text_safe": true only when the whole
check, run again on the suggestion itself, finds nothing in its words and
would change nothing more. A suggestion with a placeholder or almost nothing
left comes back with "suggested_text_safe": false and NOT_SENDABLE in
"suggested_text_issues".

An ad that collects leads (a Meta instant form, a Google lead form) gets the
same lead-form check as a page: put the form in page.forms[], ad.lead_form
or ad.forms[], shaped {"fields": [...], "consent_text": "...",
"consent_wording_ref": "..."}. A consent_wording_ref only counts when that
wording (or its key sentence) is really on the form or page.

With --approve the item counts as approved by the agent in this session
(approved_in_session), so the result doesn't carry the "needs your okay"
note next to the recorded approval.

--dry-run runs the same check and writes nothing: no compliance-log line, no
consent-log line and no approval. Use it for "what if" questions, like "would
this pass once her consent is logged?"

--empty-after (with --input) overwrites the --input file with nothing once
it's read, so no message words stay on disk. It only touches a file inside
the data folder's drafts/.check/ folder (the check's working folder, where
the skill saves the item as drafts/.check/item.json), and it empties it even
when the JSON in it can't be read. The result says what happened:
"input_emptied": true, or "input_not_emptied" with the reason in plain
words (and the check itself runs either way). --dry-run doesn't stop it:
emptying the working file isn't a record.

This is not legal advice.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _blocked(code: str, message: str, fix: str) -> dict:
    """A blocked answer with the same keys as a real check (checked_ok included), for bad input or a crash."""
    try:
        from insured_os.compliance.engine import blocked_result
        return blocked_result(code, message, fix)
    except Exception:  # noqa: BLE001  the engine itself can't load: answer with the same keys by hand
        return {"result": "blocked", "reasons": [{"code": code, "severity": "blocked", "message": message, "fix": fix}],
                "checks_run": [], "rules_version": "unknown", "checked_ok": []}


def _find_data_dir(args):
    if args.no_data:
        return None
    if args.data_dir:
        return Path(args.data_dir).expanduser()
    try:
        from insured_os import paths  # type: ignore
        return paths.find_data_folder()
    except Exception:  # noqa: BLE001
        return None


def _read_input(args) -> str:
    if args.item is not None:
        return args.item
    if args.input:
        return Path(args.input).read_text(encoding="utf-8")
    return sys.stdin.read()


CHECK_WORK_FOLDER = ("drafts", ".check")


def _empty_input(args, data_dir) -> dict:
    """--empty-after: overwrite the --input file with nothing, only inside <data folder>/drafts/.check/.
    {"input_emptied": True} or {"input_not_emptied": why}."""
    if not args.input:
        return {"input_not_emptied": "--empty-after only empties an --input file, and the item didn't come from one."}
    if data_dir is None:
        return {"input_not_emptied": "There's no data folder, so I can't tell the file is in drafts/.check/. "
                                     "I left it as it is."}
    path = Path(args.input).expanduser()
    work = Path(data_dir).expanduser().joinpath(*CHECK_WORK_FOLDER)
    try:
        inside = path.is_file() and not path.is_symlink() and \
            path.resolve().relative_to(work.resolve()) is not None
    except (ValueError, OSError):
        inside = False
    if not inside:
        return {"input_not_emptied": "%s isn't in %s, so I left it as it is. --empty-after only empties the check's "
                                     "working file there." % (path, "/".join(("<data folder>",) + CHECK_WORK_FOLDER))}
    try:
        path.write_text("", encoding="utf-8")
    except OSError as exc:
        return {"input_not_emptied": "I couldn't empty %s (%s). Delete its contents by hand."
                                     % (path, exc.__class__.__name__)}
    return {"input_emptied": True}


RECHECKED_AT_SEND = ("sms", "email", "whatsapp", "post", "linkedin")
TOOL_TEXT_CHANNELS = ("sms", "whatsapp", "voicemail")  # what goes through a tool is checked as sent by the tool


def _approved_item(item: dict, result: dict) -> dict:
    """The item the agent is really approving: with the fixed words, subject and settings when the check fixed any."""
    out = dict(item)
    res = result.get("result")
    fields = None
    if res == "fixed":
        if "rewritten_subject" in result:
            out["subject"] = result.get("rewritten_subject")
        fields = result.get("rewritten_fields")
    elif res == "warn" and "open_warnings" in result and "suggested_text" in result:
        if "suggested_subject" in result:
            out["subject"] = result.get("suggested_subject")
        fields = result.get("suggested_fields")
    for key, changes in (fields or {}).items():
        if isinstance(changes, dict):
            base = dict(out.get(key)) if isinstance(out.get(key), dict) else {}
            base.update(changes)
            out[key] = base
    return out


def _tool_send_problem(item: dict, data_dir, now, ack_warnings: bool, known_warnings) -> str:
    """For a text, WhatsApp or voicemail checked as sent by hand: check it as sent through a tool. "" when that's
    fine too. A voicemail through a tool is a prerecorded drop, so a marketing one needs written consent."""
    from insured_os.compliance import check_outgoing
    again = check_outgoing(dict(item, send_via="crm"), data_dir, now=now, dry_run=True)
    res = again.get("result")
    reasons = [r for r in again.get("reasons") or [] if isinstance(r, dict)]
    first = None
    if res in ("blocked", "fixed"):
        first = next((r for r in reasons if r.get("severity") == res), None) or {"message": "The check came back " + res + "."}
    else:
        new = [r for r in reasons if r.get("severity") == "warn" and r.get("code") not in known_warnings]
        if new and not ack_warnings:
            first = new[0]
    if first is None:
        return ""
    why = str(first.get("message") or "").strip()
    fix = str(first.get("fix") or "").strip()
    if str(item.get("item_type") or "").strip().lower() in ("voicemail", "rvm", "ringless_voicemail", "voicemail_drop"):
        return ("A voicemail you leave yourself on a call you dial doesn't need an approval. This approval is for a "
                "voicemail drop I send through a tool, which is a recording, and checked that way it has a problem: "
                + why + ((" " + fix) if fix else ""))
    return ("A text you send from your own phone doesn't need an approval. This approval is for a text I send "
            "through your CRM or texting tool, and checked that way it has a problem: " + why
            + ((" " + fix) if fix else ""))


def _approve(item: dict, result: dict, data_dir, ack_warnings: bool, now=None, as_written=False) -> dict:
    from insured_os.compliance import approvals, content, levels
    if data_dir is None:
        return {"recorded": False, "why": "No data folder, so there's nowhere to keep the approval."}
    res = result.get("result")
    if as_written and any(r.get("code") in levels.FLOOR_CODES | levels.MECHANICAL_CODES
                          for r in result.get("reasons", []) + result.get("notes", [])):
        return {"recorded": False, "why": "I can't approve this as written. Resolve the checks that always apply first."}
    if res == "blocked":
        return {"recorded": False, "why": "Blocked items can't be approved. Fix the reasons first."}
    warnings = [r for r in result.get("reasons") or [] if isinstance(r, dict) and r.get("severity") == "warn"]
    has_warning = res == "warn" or bool(warnings)
    if has_warning and not ack_warnings:
        return {"recorded": False, "why": "There are warnings. Read them with the agent, then approve with --ack-warnings."}
    if as_written and (res == "fixed" or any(r.get("severity") == "fixed" for r in result.get("reasons", []))):
        return {"recorded": False, "why": "Some checks you set to hold still need a change. Review the rewrite first."}
    if as_written and res == "warn" and "suggested_text" in result and not result.get("agent_choice"):
        return {"recorded": False, "why": "I can't approve the original words for this check. Review the rewrite first."}
    if as_written:
        text = item.get("text")
    elif res == "fixed":
        text = result.get("rewritten_text")
    elif res == "warn" and "open_warnings" in result and "suggested_text" in result:
        # Some things were fixed and warnings are still open: what the agent okays is the fixed version.
        text = result.get("suggested_text")
    else:
        text = item.get("text")
    approved = dict(item) if as_written else _approved_item(item, result)
    if not as_written and result.get("agent_choice") and res == "warn" and "suggested_text" in result:
        if (result.get("suggested_text_safe") is False or content.not_sendable(text)
                or "placeholder" in content.not_sendable(approved.get("subject"))):
            return {"recorded": False, "why": "The suggested rewrite needs more work. Check a complete version before approving it."}
    channel = approvals.item_channel(item)
    # The key the send hook will work out for this channel: a person named only by id or name is looked up.
    key, why = approvals.key_for_item(item, data_dir)
    if not key:
        return {"recorded": False, "why": why}
    tool_problem = ""
    if channel in TOOL_TEXT_CHANNELS and not item.get("automated") and \
            str(item.get("send_via") or "").strip().lower() != "crm":
        tool_problem = _tool_send_problem(dict(approved, text=text or ""), data_dir, now, ack_warnings,
                                          {r.get("code") for r in warnings})
        approved["send_via"] = "crm"
    # A planned send keeps its pass until after the send time only where the send hook can check it again
    # (texts, email, WhatsApp, posts). A site publish can't be rechecked, so its pass stays 30 minutes.
    send_at = (result.get("send_at_utc") or None) if channel in RECHECKED_AT_SEND else None
    if result.get("send_at_utc") and approved.get("send_at"):
        # Keep the planned time with its zone (UTC), never the bare local time from the item: a bare time
        # could be read in the wrong zone later. It's the same moment the check worked out.
        approved["send_at"] = result.get("send_at_utc")
    subject = approved.get("subject") if channel == "email" else None
    record = approvals.record_pass(data_dir, channel, key, text or "", res, send_at=send_at, recheck_item=approved,
                                   acked_warnings=[r.get("code") for r in warnings] if ack_warnings else None,
                                   subject=subject, as_written=as_written)
    out = {"recorded": True, "id": record["id"], "expires_at": record["expires_at"], "recipient_key": record["recipient_key"],
           "recheck_at_send": True}
    if record.get("send_at"):
        out["send_at"] = record["send_at"]
    if record.get("recheck_required"):
        out["recheck_required"] = True
        out["note"] = ("This is planned for later, so the approval lasts until 30 minutes after the send time. "
                       "The full check runs again when it goes out, and it won't send if something changed.")
    if tool_problem:
        # The pass is kept (the agent may still send it by hand), but the send hook checks every tool
        # send as a CRM text, so it would stop this one. Say so now rather than at send time.
        out["tool_send_ok"] = False
        out["note"] = ((out.get("note", "") + " ") if out.get("note") else "") + tool_problem + (
            " If I try to send it through a tool, the send will be stopped.")
    if now is not None:
        out["note"] = ((out.get("note", "") + " ") if out.get("note") else "") + (
            "This was checked for a pretend time (--now). The approval covers the words; when it really sends, "
            "the check runs again for the real time and decides whether it can go.")
    return out


def _text_from_file(item: dict, path, data_dir) -> dict:
    """The item with its text (and an email's subject) taken from a saved file, word for word, so a recheck
    of a saved draft, page or ad checks exactly what was saved. The file has to be inside the data folder."""
    from pathlib import Path
    from insured_os import records
    if data_dir is None:
        raise ValueError("I need the data folder to read a saved file.")
    p = Path(path)
    if not p.is_absolute():
        p = Path(data_dir) / p
    try:
        p.resolve().relative_to(Path(data_dir).resolve())
    except ValueError:
        raise ValueError("--text-from has to be a file inside your data folder.")
    if not p.is_file():
        raise ValueError("I can't find the saved file %s." % path)
    fm_lines, body = records.split_frontmatter(records.read_text(p))
    fm = records.parse_key_values(fm_lines)
    out = dict(item)
    out["text"] = body.strip("\n")
    subject = str(fm.get("subject") or "").strip()
    if subject and str(out.get("item_type") or fm.get("channel") or "").lower() in ("email", "e-mail", "mail"):
        out["subject"] = subject
    return out


def main(argv=None) -> int:
    from insured_os.compliance.levels import LEVELS

    ap = argparse.ArgumentParser(description="Insured OS compliance check")
    ap.add_argument("--data-dir", help="the agent's data folder (default: found the usual way)")
    ap.add_argument("--no-data", action="store_true", help="check using only the item's own fields")
    ap.add_argument("--approve", action="store_true", help="record a pass the send hook can find")
    ap.add_argument("--ack-warnings", action="store_true", help="with --approve: the agent read the warnings and said go ahead")
    ap.add_argument("--as-written", action="store_true", help="with approval and acknowledged warnings: keep the original words")
    ap.add_argument("--default-level", choices=LEVELS, help="override the default level for this check")
    ap.add_argument("--dry-run", action="store_true", help="check only: write nothing (no compliance log, consent log or approval)")
    ap.add_argument("--application", action="store_true", help="check an application case instead of an outgoing item")
    ap.add_argument("--item", help="the JSON to check, instead of stdin")
    ap.add_argument("--input", help="a file holding the JSON to check, instead of stdin")
    ap.add_argument("--now", help="pretend it's this time (ISO), for tests")
    ap.add_argument("--empty-after", action="store_true",
                    help="with --input: overwrite that file with nothing once read (only inside drafts/.check/)")
    ap.add_argument("--text-from", help="a saved file in the data folder (a pending draft, page or ad): its whole body "
                                        "below the frontmatter becomes the item's text, exactly, and an email "
                                        "draft's subject line its subject")
    ap.add_argument("--pretty", action="store_true")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        print(json.dumps(_blocked("BAD_INPUT", "The check was called the wrong way.", "Run it with --help to see the options.")))
        return 0
    if args.as_written and (not args.approve or not args.ack_warnings or args.application):
        print(json.dumps({"approval": {"recorded": False, "why":
                         "To approve the original words of a message, use --as-written with --approve and --ack-warnings."}}))
        return 0

    emptied = {}
    try:
        try:
            raw = _read_input(args)
        finally:
            if args.empty_after:
                try:
                    emptied = _empty_input(args, _find_data_dir(args))
                except Exception as exc:  # noqa: BLE001  never let this stop the check itself
                    emptied = {"input_not_emptied": "I couldn't empty the input file (%s)." % type(exc).__name__}
        item = json.loads(raw) if raw.strip() else {}
        if not isinstance(item, dict):
            raise ValueError("not an object")
        item.pop("_default_level", None)
        if args.default_level is not None:
            item["_default_level"] = args.default_level
    except Exception:  # noqa: BLE001
        bad = _blocked("BAD_INPUT", "I couldn't read what to check. It needs to be one JSON object.",
                       "Send the item as JSON, like {\"item_type\": \"sms\", \"text\": \"...\"}.")
        bad.update(emptied)
        print(json.dumps(bad))
        return 0

    if args.text_from:
        try:
            item = _text_from_file(item, args.text_from, _find_data_dir(args))
        except ValueError as exc:
            print(json.dumps(_blocked("BAD_INPUT", str(exc), "Give the saved file's path inside your data folder.")))
            return 0

    try:
        from datetime import datetime
        from insured_os.compliance import check_application, check_outgoing
        data_dir = _find_data_dir(args)
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now else None
        if args.application:
            result = check_application(item, data_dir, now=now, dry_run=args.dry_run)
        else:
            if args.approve and not args.dry_run:
                # The agent is approving it right now, so the check doesn't need to say it still needs their okay.
                item = dict(item, approved_in_session=True)
            result = check_outgoing(item, data_dir, now=now, dry_run=args.dry_run)
            if args.approve and args.dry_run:
                result["approval"] = {"recorded": False, "why": "This was a dry run, so nothing was saved. Check it again without --dry-run to approve it."}
            elif args.approve:
                result["approval"] = _approve(item, result, data_dir, args.ack_warnings, now=now,
                                              as_written=args.as_written)
    except Exception as exc:  # noqa: BLE001  fail closed
        result = _blocked("ENGINE_ERROR", "The compliance check hit a problem, so I'm holding this to be safe.",
                          "Try again. If it keeps happening, say 'run a system check'.")
        result["reasons"][0]["detail"] = "%s: %s" % (type(exc).__name__, exc)

    result.update(emptied)
    print(json.dumps(result, indent=2 if args.pretty else None, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
