"""PreToolUse hook for send tools (email, text, WhatsApp, calls, voicemail drops, social posts, ads).

What it does, in order:
1. Lets internal and draft-only tools through (team chat, AI helpers, saving a draft).
   A Composio or Zapier action runner is opened up first: the action it runs is
   judged as if it were its own tool (a lookup goes through; a send is checked;
   one it can't read, or more than one send at once, is blocked).
2. Setup never ran (no folder anywhere): asks the person at the keyboard, who reads
   the exact words and decides. A folder that exists but can't be found still blocks.
3. Blocks LinkedIn sends: LinkedIn is draft only. Blocks putting a person into an
   automated sequence, workflow or campaign: what those send later can't be
   checked here, so the agent does that step in their CRM.
4. Reads the text and the recipients. Blocks if it can't read them, and blocks an
   email whose HTML version says something other than its plain text. Every other
   public field (a post's title, YouTube and Facebook titles, a pin title, image
   alt text, descriptions, anywhere in the call, Metricool's info included) is
   read too: each needs a pass of its own unless it's already part of the
   approved words. A schedule time it can't read blocks: it's never taken as
   "send now".
5. Blocks if the text, the subject, the HTML or any of those fields has private
   details (policy numbers, health details, SSNs, bank numbers). Only findings
   the engine rates "fixed" or "blocked" count. A "warn" (something that only
   might be private) is the agent's call and never blocks here.
6. Requires an unexpired compliance pass for this exact text, recipient and
   (for email) subject, written by the compliance check when the agent approved
   it. No pass: blocked. A message to addresses the agent marked personal
   (ios_personal.py) and that aren't in the records goes without a pass; stops still count.
7. Blocks if the recipient opted out in a way that covers this message
   (decision D10: a STOP on texts or calls stops every message on that channel
   and marketing everywhere; an email unsubscribe stops email marketing; "don't
   contact me at all" stops everything). Every id, phone and email the person
   is known by counts (decision D9). A list it can't read blocks, with a fix.
8. Runs the full check again for every send, at the real moment of sending: the
   pass approved the words, the recheck decides whether it can go now. Hours,
   the call cap, opt-outs, consent and Do Not Call are all looked at again,
   for the address the tool is really sending to. If the send tool carries a
   schedule time, the check is for that time; otherwise it's for now (the real
   clock). A text or WhatsApp is checked as one sent through a tool (send_via
   crm), because the agent's own phone never runs this hook. If the recheck
   blocks, changes the words, or raises a warning the agent didn't already okay,
   the send is blocked.
9. Claims the pass so it can't be used twice, even by two sends at once, and
   lets the send go. A forward, an attachment, or a voicemail with no written
   words asks the person at the keyboard first, because those parts can't be read.

Every compliance-log line names the person (their id, else the address), their
state and, once a pass is found, the approval it used.

Fails closed: any error blocks the send with a plain reason. It also stops on
its own before Claude's hook timeout, so a very slow folder can't let a send
through unchecked.
Run through the launcher: scripts/run scripts/hooks/pre_send.py
"""

import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_common as hc  # noqa: E402

ITEM_TYPES = ("sms", "email", "whatsapp", "call", "voicemail", "post", "linkedin", "page", "ad")


COMPLIANCE_HEADER = ["timestamp", "item_type", "item_ref", "recipient_state", "checks_run", "result", "reason",
                     "text_sha256", "checked_for"]
HOOK_TIMEOUT = 60  # seconds, as in hooks/hooks.json


def _log_line(data_dir, channel, tool_name, result, reason, checks_run="send_hook", checked_for=None, state="",
              ref="", zone=""):
    """Best effort: one line in the compliance log. timestamp is the real clock (UTC, Z); checked_for is the
    time the check was for, in the person's local time with its offset. item_ref names the person (their id,
    else the address), or the tool when nobody is known yet."""
    try:
        from insured_os import records
        tool = hc.tool_segment(tool_name)
        records.append_csv(Path(data_dir) / "logs" / "compliance-log.csv", {
            "timestamp": hc.now_utc(),
            "item_type": channel,
            "item_ref": ref or tool,
            "recipient_state": state or "",
            "checks_run": checks_run,
            "result": result,
            "reason": reason,
            "checked_for": hc.checked_for_text(checked_for, data_dir, zone),
        }, header=COMPLIANCE_HEADER)
    except Exception:
        pass


# Who the current send is for, so a blocked line can name them (set as the hook learns it).
_WHO = {"ref": "", "state": "", "zone": ""}


def _log_block(data_dir, channel, tool_name, code):
    """Best effort: a blocked send still leaves a line in the compliance log."""
    _log_line(data_dir, channel, tool_name, "blocked", code, ref=_WHO["ref"], state=_WHO["state"], zone=_WHO["zone"])


def _stop(data_dir, channel, tool_name, code, message):
    if data_dir is not None:
        _log_block(data_dir, channel, tool_name, code)
    hc.block(message)


def who_is(data_dir, person_id=None, phone=None, email=None):
    """(person, ref, state, zone) for a recipient, through identity (decision D9). person is an
    identity.Person (found or not). Raises records.UnreadableFileError when a record can't be read."""
    from insured_os import identity
    person = identity.resolve(data_dir, person_id=person_id or None, phone=phone or None, email=email or None)
    ref = (person.person_id if person.found else "") or person_id or phone or email or ""
    state = person.state if person.found else ""
    zone = hc.zone_for_state(data_dir, state, person.time_zone if person.found else "")
    return person, ref, state, zone


# Only these severities stop a send here. A "warn" (say, a code that only looks like
# a policy number) is the agent's call: they saw it at check time and approved anyway.
HARD_SENSITIVE = ("fixed", "blocked")

NOT_SET_UP_ASK = ("Insured OS isn't set up yet, so there are no client records or stop requests to check this against. "
                  "If this is a personal message, or you've read the exact words above and want it to go, say yes. "
                  "If it's for a client, lead or recruit, say no, then say 'set up Insured OS'.")
# The real plugin folder: ${CLAUDE_PLUGIN_ROOT} is not set in the shell Claude runs this command in.
PERSONAL_HINT = ("Nobody this goes to is in your Insured OS records. If it's a personal message (family, a friend, "
                 "a vendor) and the agent says so, mark the address once with "
                 "`sh \"%s\" scripts/cli/ios_personal.py add \"<address>\"` "
                 "and send again. Never mark a client, lead or recruit as personal." % (hc.SCRIPTS_DIR.parent / "scripts" / "run"))


def sensitive_findings(channel, text, subject, data_dir=None):
    """Private details that need removal or explicit as-written approval."""
    if not (text or "").strip() and not (subject or "").strip():
        return []
    from insured_os.compliance import check_outgoing
    item = {
        "item_type": channel if channel in ITEM_TYPES else "sms",
        "automated": False,
        "purpose": "service",
        "recipient": {},
        "text": text,
        "subject": subject or "",
        "approved_in_session": True,
    }
    if data_dir is None:
        # No folder means no level chosen yet, so the scan stays strict.
        item["_default_level"] = "block"
    result = check_outgoing(item, data_dir, dry_run=True)
    reasons = result.get("reasons") or []
    return [r for r in reasons if isinstance(r, dict) and r.get("code") == "SENSITIVE_DATA"
            and r.get("was", r.get("severity")) in HARD_SENSITIVE]


def _stop_sensitive(data_dir, channel, tool_name):
    _stop(data_dir, channel, tool_name, "SENSITIVE_DATA",
          "I stopped this send because it has private details in it. Health details, policy numbers, "
          "Social Security numbers, bank and ID numbers never go in a message or post. "
          "Take them out and run the check again.")


PHONE_TOOL_CHANNELS = ("sms", "text", "whatsapp", "mms")
VOICEMAIL_TYPES = ("voicemail", "rvm", "ringless_voicemail", "voicemail_drop")


def _item_for_recheck(record, channel, key, text, subject):
    """The item to check again: the one approved (minus its words), with the words actually going out,
    for the address the tool is really sending to (never a phone or email copied into the item)."""
    item = dict(record.get("recheck_item") or {})
    if not item:
        # An older record with no item: check it strictly (unknown purpose counts as sales).
        item = {"item_type": channel}
    item["item_type"] = item.get("item_type") or channel
    if key and key != "audience":
        rec = dict(item.get("recipient") or {}) if isinstance(item.get("recipient"), dict) else {}
        if "@" in key:
            rec["email"] = key
        else:
            rec["phone"] = key
        item["recipient"] = rec
    item["text"] = text
    item["subject"] = subject or ""
    item["approved_in_session"] = True
    if str(item["item_type"]).lower() in PHONE_TOOL_CHANNELS and not item.get("automated"):
        # This hook only runs when Claude sends through a tool, never from the agent's own phone, so the
        # text goes out from the CRM or texting service: A2P registration and written-consent rules apply.
        item["send_via"] = "crm"
    if str(item["item_type"]).lower() in VOICEMAIL_TYPES:
        # A voicemail that goes through a tool is a prerecorded drop: a marketing one needs written consent.
        item["send_via"] = "crm"
    item.pop("send_at", None)
    return item


def _parse_utc(value):
    from datetime import datetime, timezone
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _check_at(item, data_dir, scheduled, now):
    """Run the check for the schedule time when there is a real one ahead, else for now.

    Returns (result, the time it was checked for as aware UTC).
    """
    from datetime import timedelta
    from insured_os.compliance import check_outgoing
    if scheduled is not None:
        planned = dict(item, send_at=scheduled.isoformat())
        result = check_outgoing(planned, data_dir, now=now, dry_run=True)
        when = _parse_utc(result.get("send_at_utc"))
        if when is not None and when > now + timedelta(minutes=1):
            return result, when
        # A schedule time that's already here (or can't be read) means it goes now: check for now.
    return check_outgoing(item, data_dir, now=now, dry_run=True), now


def recheck(data_dir, record, channel, key, text, subject, now=None, scheduled=None, tool_name="", log=True,
            info=None, who=None, linkedin_publish=False):
    """Run the full check again for this send, at the moment it really goes out.

    now: the moment to check for (default: the real clock). scheduled: the schedule time the send
    tool carries, if any; the check is then for that time. Returns "" when it can go, else a plain
    reason to stop. It fails when the check now says blocked, when it would change the words or
    settings (fixed, or a warn that still carries a fix), or when it raises a warning the agent
    didn't already read and okay. With log=True it writes one compliance-log line naming the person,
    their state and the approval. info (a dict), when given, gets "checked_for" (aware UTC) and "result".
    who: (ref, state, zone) when the caller already knows them.
    """
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    item = _item_for_recheck(record, channel, key, text, subject)
    if linkedin_publish:
        item.update(item_type="linkedin", linkedin_action="send")
    result, checked_for = _check_at(item, data_dir, scheduled, now)
    res = result.get("result")
    reasons = [r for r in result.get("reasons") or [] if isinstance(r, dict)]
    acked = set(record.get("acked_warnings") or [])
    first = None
    if res in ("blocked", "fixed"):
        first = next((r for r in reasons if r.get("severity") == res), None)
    else:
        # A warn can carry fixes too (the words or settings would change): that stops it, acked or not.
        first = next((r for r in reasons if r.get("severity") == "fixed"), None) or \
            next((r for r in reasons if r.get("severity") == "warn" and r.get("code") not in acked), None)
    if first is None and res in ("blocked", "fixed"):
        first = {"message": "The check came back " + res + ".", "fix": "", "code": res.upper()}
    if info is not None:
        info["checked_for"] = checked_for
        info["result"] = res
        codes_all = {str(r.get("code")) for r in reasons + [n for n in result.get("notes") or [] if isinstance(n, dict)]}
        # Decision D16: words that read as selling make it a sales touch, whatever the label said, so the
        # touch log counts it toward the call cap.
        info["reads_as_sales"] = "PURPOSE_LOOKS_LIKE_SALES" in codes_all
    if log and data_dir is not None:
        if who is None:
            who = _who_for_key(data_dir, item, key)
        ref, state, zone = who
        codes = sorted({str(r.get("code")) for r in reasons if r.get("severity") in ("blocked", "fixed", "warn")})
        approval = "approval " + str(record.get("id") or "?")
        reason = (";".join(codes) if first is not None else
                  ("ok to send" + (" (" + ";".join(codes) + " okayed by the agent)" if codes else "")))
        _log_line(data_dir, str(item.get("item_type") or channel), tool_name or "send",
                  "blocked" if first is not None else (res or "pass"), reason + "; " + approval,
                  checks_run="send_hook;recheck", checked_for=checked_for, state=state, ref=ref, zone=zone)
    if first is None:
        return ""
    why = str(first.get("message") or "").strip()
    fix = str(first.get("fix") or "").strip()
    when = "for when it's set to go" if checked_for > now else "just now"
    return ("I stopped this send because the compliance check, run again " + when + ", found a problem: "
            + why + ((" " + fix) if fix else "") + " Nothing went out. Check it again and approve it before it sends.")


def _who_for_key(data_dir, item, key):
    """(ref, state, zone) for a log line, from the approval key and the item. Never raises."""
    rec = item.get("recipient") if isinstance(item.get("recipient"), dict) else {}
    if key == "audience":
        return "audience", "", hc.agent_zone(data_dir)
    try:
        _p, ref, state, zone = who_is(data_dir, phone=key if "@" not in key else None,
                                      email=key if "@" in key else None)
        return ref, state or str(rec.get("state") or ""), zone
    except Exception:  # noqa: BLE001  logging never stops anything
        return key, str(rec.get("state") or ""), hc.agent_zone(data_dir)


OPTOUT_UNREADABLE = ("I couldn't read your opt-out list, so I can't be sure this person didn't opt out, "
                     "and I stopped the send. If logs/opt-outs.csv (or consent-log.csv) is open in Excel or "
                     "another program, close it and try again. If it keeps happening, say 'run a "
                     "system check'.")
HTML_MISMATCH = ("I stopped this email because its formatted (HTML) version doesn't say the same thing as the "
                 "text you approved, and the formatted version is what most people see. Send it with only the "
                 "approved text, or put the same words in both and run the check again.")
ALREADY_USED = ("This approval was already used by another send a moment ago, so I stopped this one. "
                "Each approval covers one send. Nothing went out from this call.")
ENROLLMENT = ("I stopped this because it puts the person into an automated sequence, workflow or campaign, and "
              "those send messages later that Insured OS can't see or check when they go out. Nothing was changed. "
              "Add them yourself in your CRM, after you've checked the sequence's messages and that they agreed "
              "to automated texts and calls.")
REPLY_NEEDS_TO = ("Replies need the person's email in `to` so I can match the approval. Add `to` with their "
                  "address and send again. Nothing went out.")
SCHEDULE_UNREADABLE = ("I can't read when this is set to go ({raw}), so I can't check the calling hours for it, and "
                       "I stopped it. Nothing went out. Give the time as a full date and time with their time zone, "
                       "like 2026-11-16T10:00:00-05:00, and send again.")
EXTRA_NOT_APPROVED = ("I stopped this because it also has words in {field} that weren't part of what you approved "
                      "(\"{text}\"). Titles, alt text and descriptions go out too, so they need the check. Run "
                      "them through the check and approve them, or take them out. Nothing went out.")
ATTACHMENT_ASK = ("This email has an attachment I can't read. Make sure it has no health details, policy numbers, "
                  "Social Security numbers or bank numbers before you allow it.")
FORWARD_ASK = ("Read the full subject and forwarded email before you allow this. "
               "Check for health details, policy numbers, Social Security numbers and bank details.")
VOICEMAIL_ASK = ("This voicemail is a recording I can't listen to. The time, the call limits and their consent "
                 "were checked. Please make sure the recording makes no promises and has no private details "
                 "before you allow it.")


def _opt_out_message(status, channel, purpose):
    """Plain words for a stop on record that covers this send (D10)."""
    word = {"sms": "texts", "whatsapp": "WhatsApp messages", "email": "email", "call": "calls",
            "voicemail": "calls"}.get(channel, "messages")
    note = str((status or {}).get("note") or "").strip()
    if (status or {}).get("all_messages"):
        lead = "This person asked not to be contacted by %s, so I can't send this. Their opt-out is on record." % word
    else:
        lead = ("This person asked not to get marketing, and this is checked as a sales or marketing message, so I "
                "can't send it. Their opt-out is on record.")
    return (lead + ((" " + note) if note else "") + " If they've since asked to hear from you again, record their "
            "new consent first. Nothing went out.")


def _opt_out_status(data_dir, person, channel, purpose):
    """records.opt_out_status for this person on this channel, or a strict stand-in on an older records module.
    Returns (stopped, status)."""
    from insured_os import records
    lookup = {"person_id": person.person_id or None,
              "phone": (person.phones[0] if person.phones else None),
              "email": (person.emails[0] if person.emails else None)}
    if hasattr(records, "opt_out_status"):
        ch = "call" if channel == "voicemail" else channel
        status = records.opt_out_status(data_dir, ch, person=person) if ch in records.CHANNELS else None
        if status is None:
            stopped = records.is_opted_out(data_dir, **lookup)
            return stopped, {"all_messages": stopped}
        service = str(purpose or "").strip().lower() in SERVICE_PURPOSES
        stopped = bool(status.get("all_messages") or (not service and status.get("marketing")))
        return stopped, status
    stopped = records.is_opted_out(data_dir, **lookup)
    return stopped, {"all_messages": stopped}


# Purposes that aren't selling. Anything else (sales, marketing, unknown) is checked as marketing.
SERVICE_PURPOSES = ("service", "reminder", "education", "transactional", "birthday", "review")


def run(hook_input):
    tool_name = str(hook_input.get("tool_name") or "")
    tool_input = hook_input.get("tool_input") or {}
    tool_use_id = str(hook_input.get("tool_use_id") or "")

    kind = hc.classify_tool(tool_name, tool_input)
    if kind in ("read", "internal", "draft", "other"):
        if kind == "other":
            _honour_stop_on_short_message(tool_name, tool_input)
        hc.allow()

    # A Composio or Zapier runner: judge the action it runs as its own tool.
    runner_name = tool_name
    runner_problem = ""
    if kind == "runner":
        runner_input = tool_input
        tool_name, tool_input, runner_problem = hc.unwrap_runner(tool_name, tool_input)
        if not tool_name:
            # No send inside. A short message on an unfamiliar action still honours a stop.
            for action in hc.runner_actions(runner_input) or []:
                slug = hc._words(str(action["name"]))
                inner_name = "mcp__" + (slug[0] if slug else "runner") + "__" + "_".join(slug[1:] or slug)
                if hc.classify_tool(inner_name, action["input"]) == "other":
                    _honour_stop_on_short_message(inner_name, action["input"])
            hc.allow()
        if not runner_problem:
            inner = hc.classify_tool(tool_name, tool_input)
            if inner in ("read", "internal", "draft", "other"):
                if inner == "other":
                    _honour_stop_on_short_message(tool_name, tool_input)
                hc.allow()

    data_dir = hc.find_data_dir()
    if data_dir is None:
        folder_problem = hc.missing_folder_message(hc.SETUP_FIRST)
        if folder_problem == hc.SETUP_FIRST:
            # Never set up: there are no client records or stops to check yet. Nothing forced (rule 9):
            # the person at the keyboard reads the exact words in the prompt and decides.
            hc.ask(NOT_SET_UP_ASK)
        # A folder exists but can't be found (two folders, a moved folder, a damaged pointer): its stops
        # can't be checked, so hold.
        hc.block(folder_problem)

    channel = hc.channel_for(tool_name, tool_input)
    _WHO.update(ref="", state="", zone="")

    if runner_problem:
        _stop(data_dir, channel, runner_name, "RUNNER_UNREADABLE", "I stopped this because " + runner_problem[0].lower()
              + runner_problem[1:] + " Nothing went out.")

    linkedin_publish = hc.linkedin_auto_publish(tool_name, tool_input)
    if linkedin_publish:
        from insured_os.compliance import levels
        if levels.level_for("LINKEDIN_DRAFT_ONLY", levels.load(data_dir)) == "block":
            _stop(data_dir, "linkedin", tool_name, "LINKEDIN_DRAFT_ONLY",
                  "LinkedIn is draft only. I'll give you the text and you post or send it yourself in LinkedIn. "
                  "That keeps your account safe under LinkedIn's rules.")
        channel = "linkedin"

    if hc.is_enrollment_tool(tool_name):
        _stop(data_dir, channel, tool_name, "AUTOMATION_ENROLLMENT", ENROLLMENT)

    fields = hc.extract_send_fields(tool_name, tool_input)

    if fields["unreadable"]:
        _stop(data_dir, channel, tool_name, "UNREADABLE",
              "I stopped this send because " + fields["unreadable"] + ". "
              "Put the message text and the recipient in the send itself so the compliance check can see them, "
              "then try again.")

    if fields.get("html_mismatch"):
        _stop(data_dir, channel, tool_name, "HTML_MISMATCH", HTML_MISMATCH)

    scheduled, sched_problem = hc.schedule_info(tool_name, tool_input)
    if sched_problem:
        _stop(data_dir, channel, tool_name, "SCHEDULE_UNREADABLE", SCHEDULE_UNREADABLE.format(raw=sched_problem))

    from insured_os import records

    # A LinkedIn public-post approval never covers a message to an unidentified profile.
    audience = fields["audience"]
    if linkedin_publish and audience:
        action_words = set(hc._words(hc.tool_segment(tool_name)))
        audience = bool(action_words & {"post", "posts", "article", "comment", "comments"}) and not bool(
            action_words & {"message", "messages", "dm", "inmail", "connect", "invite", "invitee"})

    # Who it goes to, as approval keys, each with the person behind it (every id, phone and email they have).
    targets = []  # (key, person or None, ref, state, zone)
    if audience:
        targets.append(("audience", None, "audience", "", hc.agent_zone(data_dir)))
        _WHO.update(ref="audience", zone=hc.agent_zone(data_dir))
    else:
        if not fields["recipients"]:
            seg = hc.tool_segment(tool_name).lower()
            if channel == "email" and "reply" in seg:
                _stop(data_dir, channel, tool_name, "UNKNOWN_RECIPIENT", REPLY_NEEDS_TO)
            _stop(data_dir, channel, tool_name, "UNKNOWN_RECIPIENT",
                  "I can't tell who this goes to, so I can't match it to a compliance check. "
                  "Put the person's email or phone number in the send and try again.")
        for r in fields["recipients"]:
            try:
                if r["kind"] == "email":
                    person, ref, state, zone = who_is(data_dir, email=r["key"])
                    key = r["key"]
                elif r["kind"] == "phone":
                    person, ref, state, zone = who_is(data_dir, phone=r["key"])
                    key = r["key"]
                else:
                    person, ref, state, zone = who_is(data_dir, person_id=r["raw"])
                    key = hc.recipient_key_for_person(person.record if person.found else None, channel)
                    if not key:
                        _stop(data_dir, channel, tool_name, "UNKNOWN_RECIPIENT",
                              "I can't match \"" + r["raw"] + "\" to anyone in your Insured OS records, "
                              "so I can't check consent or opt-outs. Send it to their email or phone number instead.")
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001  an unreadable record never counts as "nobody"
                msg = hc.unreadable_file_message(exc, "send")
                if not msg:
                    raise
                _stop(data_dir, channel, tool_name, "RECORDS_UNREADABLE", msg)
            if not _WHO["ref"]:
                _WHO.update(ref=ref, state=state, zone=zone)
            targets.append((key, person, ref, state, zone))

    # Scan the whole payload, including the subject, HTML and other fields.
    hits = sensitive_findings(channel, fields["all_text"], fields["subject"], data_dir)
    if any(r["severity"] in HARD_SENSITIVE for r in hits):
        _stop_sensitive(data_dir, channel, tool_name)

    # Every piece of text needs a fresh pass for every recipient: the message, and any title, alt text or
    # description that isn't already part of it.
    from insured_os.compliance import approvals
    channels = [channel] if channel != "message" else ["sms", "email", "whatsapp"]
    pieces = [(t, None) for t in (fields["segments"] or [""])] + [(e["text"], e["field"]) for e in fields.get("extra") or []]
    subject = fields["subject"] or ""
    forward = hc.tool_segment(tool_name).lower().startswith("forward")
    # A forward can inherit a subject from a message ID. It always asks the
    # agent to read that subject and the quoted email before allowing the call.
    subject_supplied = any(key.lower() in hc.SUBJECT_KEYS for key in tool_input)
    checked_subject = None if forward and not subject_supplied else subject
    # Nobody it goes to is in the Insured OS records (a friend, family, a vendor). Marked personal by the
    # agent: it goes without a pass, stops still checked. Not marked yet: blocked, with how to mark it.
    unknown = (not audience and bool(targets) and not linkedin_publish
               and all(person is not None and not person.found for _k, person, _r, _s, _z in targets))
    personal = False
    if unknown:
        from insured_os import personal as personal_list
        try:
            personal = all(personal_list.is_personal(data_dir, key) for key, *_rest in targets)
        except Exception as exc:  # noqa: BLE001  an unreadable list never counts as personal
            _stop(data_dir, channel, tool_name, "RECORDS_UNREADABLE", hc.unreadable_file_message(exc, "send")
                  or "I couldn't read your personal contacts list, so I stopped this send to be safe.")
    found = []
    for text, field in pieces:
        for key, person, ref, state, zone in targets:
            record = None
            used_channel = channel
            for ch in channels:
                record = approvals.find_pass(data_dir, ch, key, text, subject=checked_subject if ch == "email" else None)
                if record:
                    used_channel = ch
                    break
            if not record:
                if person is not None:
                    _check_opt_out(data_dir, person, channel if channel != "message" else "sms", "service",
                                   tool_name)
                if personal and not field:
                    for _k, other, _r, _s, _z in targets:
                        _check_opt_out(data_dir, other, channel if channel != "message" else "sms", "service",
                                       tool_name)
                    _log_line(data_dir, channel, tool_name, "allowed", "PERSONAL_CONTACT",
                              ref=_WHO["ref"], state=_WHO["state"], zone=_WHO["zone"])
                    hc.allow()
                if unknown and not field:
                    _stop(data_dir, channel, tool_name, "NOT_APPROVED", hc.NEEDS_CHECK + " " + PERSONAL_HINT)
                if field:
                    short = text if len(text) <= 60 else text[:57].rstrip() + "..."
                    _stop(data_dir, channel, tool_name, "NOT_APPROVED",
                          EXTRA_NOT_APPROVED.format(field=field, text=short))
                if channel == "email" and approvals.find_pass(data_dir, "email", key, text):
                    _stop(data_dir, channel, tool_name, "SUBJECT_NOT_APPROVED",
                          "The message was approved, but not with this subject line. The subject is part of what "
                          "goes out, so it needs the check too. Run the check with this subject and approve it.")
                _stop(data_dir, channel, tool_name, "NOT_APPROVED", hc.NEEDS_CHECK)
            found.append((record, used_channel, key, text, person, (ref, state, zone)))

    # Opt-outs, for every id, phone and email the person is known by, as far as they cover this message (D10).
    for record, ch, key, text, person, who in found:
        if person is not None:
            purpose = str((record.get("recheck_item") or {}).get("purpose") or "")
            _WHO.update(ref=who[0], state=who[1], zone=who[2])
            _check_opt_out(data_dir, person, ch, purpose, tool_name)

    if hits and not all(record.get("as_written") is True and "SENSITIVE_DATA" in (record.get("acked_warnings") or [])
                        for record, _ch, _key, _text, _person, _who in found):
        _stop_sensitive(data_dir, channel, tool_name)

    # The pass approved the words. The full check, run again for the real moment of sending, decides
    # whether it can go now (hours, the call cap, opt-outs, consent, Do Not Call).
    checked = []
    for record, ch, key, text, person, who in found:
        info = {}
        _WHO.update(ref=who[0], state=who[1], zone=who[2])
        problem = recheck(data_dir, record, ch, key, text, subject, scheduled=scheduled, tool_name=tool_name,
                          info=info, who=who, linkedin_publish=linkedin_publish)
        if problem:
            _stop(data_dir, ch, tool_name, "RECHECK_FAILED", problem)
        checked.append(info)

    from datetime import datetime, timezone
    real_now = datetime.now(timezone.utc)
    for (record, ch, key, text, person, who), info in zip(found, checked):
        purpose = str((record.get("recheck_item") or {}).get("purpose") or "")
        if info.get("reads_as_sales"):
            purpose = "marketing"
        when = info.get("checked_for")
        details = {"tool_use_id": tool_use_id, "tool": tool_name, "send_channel": ch, "purpose": purpose,
                   "recipient_key": key, "person_id": who[0] if who[0] != key else "", "recipient_state": who[1]}
        if when is not None and when > real_now:
            details["scheduled_for"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        used = approvals.consume(data_dir, ch, key, text, record_id=record.get("id"), details=details)
        if used is None:
            _stop(data_dir, ch, tool_name, "ALREADY_USED", ALREADY_USED)

    asks = []
    if forward:
        asks.append(FORWARD_ASK)
    if fields.get("attachments"):
        asks.append(ATTACHMENT_ASK)
    if channel == "voicemail" and not any(t for t in fields["segments"]):
        asks.append(VOICEMAIL_ASK)
    if asks:
        hc.ask(" ".join(asks))
    hc.allow()


def _honour_stop_on_short_message(tool_name, tool_input):
    """Floor rule 1 for an unfamiliar action with a phone or email and a few words to say.

    It's too short to be sure it's a message, so it isn't held for approval. A stop on file
    for that person still holds it.
    """
    if not hc.short_message_to_person(tool_name, tool_input):
        return
    data_dir = hc.find_data_dir()
    if data_dir is None:
        return
    for r in hc.extract_recipients(tool_input):
        if r["kind"] not in ("phone", "email"):
            continue
        channel = "sms" if r["kind"] == "phone" else "email"
        try:
            person = who_is(data_dir, **{r["kind"]: r["key"]})[0]
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001  an unreadable record never counts as "nobody"
            msg = hc.unreadable_file_message(exc, "send")
            if not msg:
                raise
            _stop(data_dir, channel, tool_name, "RECORDS_UNREADABLE", msg)
        _check_opt_out(data_dir, person, channel, "service", tool_name)


def _check_opt_out(data_dir, person, channel, purpose, tool_name):
    try:
        stopped, status = _opt_out_status(data_dir, person, channel, purpose)
    except Exception as exc:  # noqa: BLE001  an unreadable list never counts as "no opt-outs"
        _stop(data_dir, channel, tool_name, "OPTOUT_UNREADABLE",
              hc.unreadable_file_message(exc, "send") or OPTOUT_UNREADABLE)
    if stopped:
        _stop(data_dir, channel, tool_name, "OPTED_OUT", _opt_out_message(status, channel, purpose))


def main():
    hc.start_deadline(HOOK_TIMEOUT - 10)
    try:
        hook_input = hc.read_hook_input()
        run(hook_input)
    except SystemExit:
        raise
    except BaseException as exc:  # fail closed
        hc.block(hc.unreadable_file_message(exc, "send")
                 or hc.SEND_CRASH + " (Details for support: " + type(exc).__name__ + ")")


if __name__ == "__main__":
    main()
