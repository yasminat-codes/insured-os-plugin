"""Evidence and manual fallbacks for one host and one workflow (C05, OP17)."""

import json
import re
from datetime import date
from pathlib import Path

from . import operations, paths

HOSTS = ("claude-code", "cowork", "chatgpt-desktop", "chatgpt-web", "plain-chat")
ACTIONS = ("files", "runtime", "local_read", "local_write", "connector_read", "connector_write",
           "approval_enforcement", "send", "book", "schedule", "watched_portal")
STATUSES = ("verified", "manual", "unverified", "unavailable")
EXTERNAL = ACTIONS[4:]
EVIDENCE_FILE = Path("rules") / "host-capabilities.json"
TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9._-]{0,63}")
WORKFLOWS = {
    "follow-up": ("follow-up", "Review one due task, check the draft, and confirm the actual outcome."),
    "crm-copy": ("setup", "Save one local record and verify the matching CRM receipt."),
    "case": ("case-tracker", "Check one pending requirement against its dated source and name its owner."),
    "application": ("application-helper", "Run one preflight and check where missing or disputed facts are listed."),
    "client-care": ("client-care", "Verify one service action against its source and record an observed outcome."),
}
FALLBACKS = {
    "files": "Use a summary in chat or share the minimum permitted excerpt.",
    "runtime": "Prepare the steps in chat and have the agent carry them out.",
    "local_read": "Ask the agent for the minimum information needed.",
    "local_write": "Show what to copy and ask the agent whether they saved it.",
    "connector_read": "Use an authorized export or a confirmed local record.",
    "connector_write": "Keep the local result and leave the CRM copy pending until a receipt is observed.",
    "approval_enforcement": "Keep the work draft-only for agent review.",
    "send": "Keep the message as a draft for the agent’s usual check and approval.",
    "book": "Keep a planned reminder and ask the agent to confirm the calendar entry.",
    "schedule": "Prepare the schedule for the agent to set up and confirm manually.",
    "watched_portal": "Show a preparation checklist and let the agent operate the portal.",
}


def _validate(row):
    fields = ("host", "action", "plan", "tool", "status", "artifact", "checked_on", "result")
    if not isinstance(row, dict) or set(row) != set(fields):
        raise ValueError("Use a host, action, plan, tool, status, artifact, check date and result.")
    if row["host"] not in HOSTS or row["action"] not in ACTIONS or row["status"] not in STATUSES:
        raise ValueError("Choose a known host, action and status.")
    for field in ("plan", "tool", "artifact"):
        if not isinstance(row[field], str) or not TOKEN.fullmatch(row[field]):
            raise ValueError("Use short labels for the plan, tool and tested artifact. Keep private data out.")
    if row["result"] not in ("passed", "failed", "manual", "untested"):
        raise ValueError("Choose a recorded test result.")
    if (row["status"] == "verified") != (row["result"] == "passed"):
        raise ValueError("Verified requires a passing observation of this exact action.")
    try:
        date.fromisoformat(row["checked_on"])
    except (TypeError, ValueError):
        raise ValueError("Use the date the action was observed in YYYY-MM-DD form.") from None
    return dict(row)


def _load(data_dir):
    p = Path(data_dir) / EVIDENCE_FILE
    if not p.exists():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("The saved capability evidence must be a list.")
    return [_validate(row) for row in raw]


def record(data_dir, observation):
    """Record explicit evidence for a single action without testing or executing it."""
    row = _validate(observation)
    p = Path(data_dir) / EVIDENCE_FILE
    p.parent.mkdir(exist_ok=True)
    dimensions = ("host", "action", "plan", "tool")
    with paths.file_lock(p):
        rows = [old for old in _load(data_dir) if any(old[k] != row[k] for k in dimensions)]
        paths.write_text_safely(p, json.dumps(rows + [row], indent=2) + "\n")
    return row


def matrix(data_dir, host, plan, tool, tool_visible=False):
    """Return action statuses for one selected surface, capability and currently visible tool."""
    if host not in HOSTS or not TOKEN.fullmatch(plan) or not TOKEN.fullmatch(tool):
        raise ValueError("Choose a known host and short plan and tool labels.")
    saved = {row["action"]: row for row in _load(data_dir)
             if (row["host"], row["plan"], row["tool"]) == (host, plan, tool)}
    actions = {}
    for action in ACTIONS:
        prior = saved.get(action)
        state = prior["status"] if prior else "unverified"
        if (host == "plain-chat" or host == "chatgpt-web") and action in ACTIONS[:4]:
            state = "manual"
        elif action in EXTERNAL and not tool_visible:
            state = "unavailable"
        actions[action] = {"status": state, "fallback": FALLBACKS[action], "observation": prior}
    return {"host": host, "plan": plan, "tool": tool, "tool_visible": tool_visible, "actions": actions}


def diagnose(data_dir, workflow, capabilities, missing_data=False, habit_gap=False, permission=False):
    """Choose one evidence-backed improvement and report the four possible causes separately."""
    owner, success = WORKFLOWS[workflow]
    action = {"crm-copy": "connector_write", "application": "watched_portal"}.get(workflow, "local_write")
    state = capabilities["actions"][action]["status"]
    unresolved = operations.pending(data_dir) if workflow == "crm-copy" else []
    failed = next((event for event in unresolved if event.get("phase") in ("failed", "outcome_unknown")
                   and event.get("action") in operations.CONTACT_ACTIONS), None)
    gaps = {"data": bool(missing_data), "habit": bool(habit_gap), "capability": state != "verified",
            "permission": not permission}
    reference = failed.get("operation_id", "") if failed else ""
    if not permission:
        next_step = "Ask which records and actions the agent permits before trying the workflow."
    elif missing_data:
        next_step = "Ask for the missing fact or source and verify it before changing a record."
    elif failed:
        next_step = "Find the observed outcome of the unfinished CRM copy before retrying it."
    elif gaps["capability"]:
        next_step = capabilities["actions"][action]["fallback"]
    elif habit_gap:
        next_step = "Choose one point in the existing routine to record the result and its next step."
    else:
        next_step = "Keep the current workflow if it works."
    return {"workflow": workflow, "gaps": gaps, "owner": owner, "next_step": next_step,
            "success_check": success, "operation_ref": reference}
