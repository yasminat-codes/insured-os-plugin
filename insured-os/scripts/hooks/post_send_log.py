"""PostToolUse hook for send tools: write the touch log and the compliance log.

After a message, email, call or post goes out, this adds:
- one line per recipient to logs/touch-log.csv (direction "out"), and
- one line to logs/compliance-log.csv saying it went out after a passing check,
  naming the person (their id, else the address), their state and the approval used.

The channel and purpose come from the approval the send hook used for this
call (it notes them, with the tool call's id, when it uses the pass), so a
text sent through a generic "send message" tool is logged as a text and
counts toward a state's call cap. With no such note, a send to a phone
number through a tool that doesn't say its kind is logged as a text.
A Composio or Zapier runner is logged as the action it ran.

Times: the touch line's timestamp is when the message really goes out. For a
send handed to another tool's scheduler (a send_at on Twilio, a Metricool
post for later), that's the scheduled time, so the call cap counts it in the
right 24 hours (decision D14). The compliance line says it was scheduled and
can't be checked again when it goes. Timestamps are UTC with a Z.

It never blocks anything and never fails loudly: the send already happened,
so a logging problem is noted on stderr and the hook exits 0.
Run through the launcher: scripts/run scripts/hooks/post_send_log.py
"""

import csv
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

sys.path.insert(0, str(Path(__file__).resolve().parent))

TOUCH_HEADER = ["timestamp", "person_id", "channel", "direction", "purpose", "template_id", "approved_by",
                "compliance_check"]
COMPLIANCE_HEADER = ["timestamp", "item_type", "item_ref", "recipient_state", "checks_run", "result", "reason",
                     "text_sha256", "checked_for"]


PENDING_NOTE = ("Insured OS couldn't add this send to {name} because the file is open in another program "
                "(Excel, maybe). The line is saved next to it in {pending} and moves into {name} the next time "
                "the file is free. Close {name} when you can. The message went out.\n")


def _append(path: Path, header, row):
    """records.append_csv when it's there, else a plain CSV append with the same columns.

    When the log is locked (open in Excel), records writes the line to a .pending.csv file next to it,
    which every reader also counts. Say so plainly, so the agent knows where it went.
    """
    try:
        from insured_os import records
        written = records.append_csv(path, row, header=header)
        if written is not None and str(written).endswith(".pending.csv"):
            sys.stderr.write(PENDING_NOTE.format(name="logs/" + Path(path).name,
                                                 pending="logs/" + Path(str(written)).name))
        return
    except ImportError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    if not new:
        # Logs are add-only: follow the file's own columns (an older file may not have checked_for).
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            first = next(csv.reader(fh), None)
        if first:
            header = [h.strip() for h in first]
    with open(path, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        if new:
            w.writerow(header)
        w.writerow(["" if row.get(c) is None else str(row.get(c)) for c in header])


def _response_failed(resp) -> bool:
    if isinstance(resp, dict):
        if resp.get("isError") is True or resp.get("is_error") is True:
            return True
        if resp.get("error") and not resp.get("id"):
            return True
    return False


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


def run(hook_input):
    import hook_common as hc
    from datetime import datetime, timezone

    tool_name = str(hook_input.get("tool_name") or "")
    tool_input = hook_input.get("tool_input") or {}
    if _response_failed(hook_input.get("tool_response")):
        return
    if hc.classify_tool(tool_name, tool_input) == "runner":
        tool_name, tool_input, problem = hc.unwrap_runner(tool_name, tool_input)
        if not tool_name or problem:
            return
    if hc.classify_tool(tool_name, tool_input) != "send":
        return
    data_dir = hc.find_data_dir()
    if data_dir is None:
        return
    fields = hc.extract_send_fields(tool_name, tool_input)
    channel = fields["channel"]
    uses = []
    try:
        from insured_os.compliance import approvals
        uses = approvals.uses_for(data_dir, tool_use_id=str(hook_input.get("tool_use_id") or ""), tool=tool_name)
    except Exception:  # noqa: BLE001  the log still gets a line without the note
        uses = []
    used_channel = next((str(u.get("send_channel")) for u in reversed(uses) if u.get("send_channel")), "")
    if channel == "message" and used_channel:
        channel = used_channel
    elif channel == "message" and fields["recipients"] and all(r["kind"] == "phone" for r in fields["recipients"]):
        channel = "sms"  # a message to a phone number is a text
    template_id = ""
    for key in ("template_id", "templateId", "template", "template_name", "templateName"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            template_id = val.strip()
            break
    approved_by = "auto_template" if template_id else "agent"
    purpose = str(tool_input.get("purpose") or "").strip().lower()
    if not purpose:
        purpose = next((str(u.get("purpose")).lower() for u in reversed(uses) if u.get("purpose")), "")

    # When it really goes out: the scheduled time the send hook checked for, else the time in the call.
    real_now = datetime.now(timezone.utc)
    scheduled = next((_parse_utc(u.get("scheduled_for")) for u in reversed(uses) if u.get("scheduled_for")), None)
    if scheduled is None:
        try:
            when = hc.schedule_time(tool_name, tool_input)
        except Exception:  # noqa: BLE001
            when = None
        if when is not None and when.tzinfo is not None and when > real_now:
            scheduled = when
    if scheduled is not None and scheduled <= real_now:
        scheduled = None
    stamp = scheduled.strftime("%Y-%m-%dT%H:%M:%SZ") if scheduled else hc.now_utc()
    logs = Path(data_dir) / "logs"

    people, states, zone = [], [], ""
    if fields["recipients"]:
        try:
            from insured_os import identity
        except ImportError:
            identity = None
        for r in fields["recipients"]:
            use = next((u for u in reversed(uses) if u.get("recipient_key") == r["key"] and r["key"]), None)
            person_id = str((use or {}).get("person_id") or "")
            state = str((use or {}).get("recipient_state") or "")
            if not person_id and identity is not None:
                try:
                    if r["kind"] == "email":
                        person = identity.resolve(data_dir, email=r["key"])
                    elif r["kind"] == "phone":
                        person = identity.resolve(data_dir, phone=r["key"])
                    else:
                        person = identity.resolve(data_dir, person_id=r["raw"])
                    if person.found:
                        person_id = person.person_id
                        state = state or person.state
                        zone = zone or hc.zone_for_state(data_dir, person.state, person.time_zone)
                except Exception:
                    person_id = ""
            # Fall back to the phone or email so the touch still counts for this person.
            people.append(person_id or r["key"] or r["raw"])
            if state and state not in states:
                states.append(state)
    else:
        people.append("audience")

    for pid in people:
        _append(logs / "touch-log.csv", TOUCH_HEADER, {
            "timestamp": stamp,
            "person_id": pid,
            "channel": channel,
            "direction": "out",
            "purpose": purpose,
            "template_id": template_id,
            "approved_by": approved_by,
            "compliance_check": "pass",
        })
    approval_ids = []
    for u in uses:
        if u.get("consumed") and u.get("consumed") not in approval_ids:
            approval_ids.append(str(u.get("consumed")))
    reason = "sent after a passing compliance check"
    if scheduled:
        reason = ("handed to " + hc.tool_segment(tool_name) + " to send at " + hc.checked_for_text(scheduled, data_dir, zone)
                  + " after a passing compliance check; it can't be checked again when it goes")
    if approval_ids:
        reason += " (approval " + ", ".join(approval_ids) + ")"
    _append(logs / "compliance-log.csv", COMPLIANCE_HEADER, {
        "timestamp": hc.now_utc(),
        "item_type": channel,
        "item_ref": ";".join(people) or hc.tool_segment(tool_name),
        "recipient_state": ";".join(states),
        "checks_run": "send_hook;sent",
        "result": "pass",
        "reason": reason,
        "checked_for": hc.checked_for_text(scheduled or real_now, data_dir, zone),
    })


def main():
    try:
        import hook_common as hc
        run(hc.read_hook_input())
    except BaseException as exc:  # never block, never crash loudly
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            sys.exit(0)
        reason = str(getattr(exc, "reason", "") or "").strip()
        fix = str(getattr(exc, "fix", "") or "").strip()
        if reason or fix:
            sys.stderr.write("The message went out, but Insured OS couldn't add it to your logs. "
                             + " ".join(x for x in (reason, fix) if x) + "\n")
        else:
            sys.stderr.write("Insured OS couldn't write the touch log for this send (" + type(exc).__name__
                             + "). The message went out; add the touch by hand if you track it.\n")
    sys.exit(0)


if __name__ == "__main__":
    main()
