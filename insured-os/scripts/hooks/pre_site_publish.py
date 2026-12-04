"""PreToolUse hook for website deploy and publish tools (Lovable, Higgsfield, Vercel and friends).

A website is advertising, and it's public. So a deploy or publish goes ahead
only when the agent checked and approved the page in the last 30 minutes.

What it does, in order:
1. Blocks if the data folder can't be found (setup hasn't run).
2. If the tool call carries readable page text (any free-text field, nested ones too), blocks on private details
   (only findings the engine rates "fixed" or "blocked"; a "warn" never blocks).
3. Requires an unexpired, unused compliance pass for item_type "page" and
   recipient "audience" (written by ios_check.py --approve after the agent
   approved the page). No pass: blocked.
4. Claims the pass so one approval covers one publish, even when two publishes
   start at once, and lets it go.

Match the approved page when its content is supplied. Ask the agent to check
the live target's preview before a deploy, since the service controls its content.

Fails closed: any error blocks the publish with a plain reason. It also stops
on its own before Claude's hook timeout.
Run through the launcher: scripts/run scripts/hooks/pre_site_publish.py
"""

import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_common as hc  # noqa: E402

SETUP_FIRST = ("Insured OS isn't set up yet, so I can't check this page before it goes live. "
               "Say 'set up Insured OS' first.")
NOT_SET_UP_ASK = ("Insured OS isn't set up yet, so there's no compliance check on this page. "
                  "If this site has nothing to do with your insurance business, or you've checked the preview "
                  "and want it live, say yes. If it's your agency site, say no, then say 'set up Insured OS'.")
NEEDS_PAGE_CHECK = ("This puts a web page live, so it needs a compliance check first. "
                    "Ask me to check the page. Once you approve it, publish within 30 minutes.")
PRIVATE_DETAILS = ("I stopped this publish because the page has private details in it. Health details, policy numbers, "
                   "Social Security numbers, bank and ID numbers never go on a web page. "
                   "Take them out and run the check again.")
ALREADY_USED = ("This page approval was already used by another publish a moment ago, so I stopped this one. "
                "Each approval covers one publish. Nothing went live from this call.")
CONFIRM_PAGE = ("Open the preview for this exact site and check every page that would go live. "
                "Confirm only if you've read those words and want to publish them.")
_PAGE_COPY_KEYS = {"body", "content", "html", "page_content", "page_text", "text"}
PUBLISH_CRASH = ("Something went wrong inside the Insured OS safety check, so I stopped this publish to be safe. "
                 "Nothing went live. Try again, and if it keeps happening say 'run a system check'.")


def _log_block(data_dir, tool_name, code):
    """Best effort: a blocked publish still leaves a line in the compliance log."""
    try:
        from insured_os import records
        records.append_csv(Path(data_dir) / "logs" / "compliance-log.csv", {
            "timestamp": hc.now_utc(),
            "item_type": "page",
            "item_ref": hc.tool_segment(tool_name),
            "recipient_state": "",
            "checks_run": "site_publish_hook",
            "result": "blocked",
            "reason": code,
            "checked_for": hc.checked_for_text(None, data_dir),
        }, header=["timestamp", "item_type", "item_ref", "recipient_state", "checks_run", "result", "reason",
                   "text_sha256", "checked_for"])
    except Exception:
        pass


def _stop(data_dir, tool_name, code, message):
    if data_dir is not None:
        _log_block(data_dir, tool_name, code)
    hc.block(message)


def page_text(tool_input):
    """Any page words the tool call carries (most deploys carry none): the title, the main text and every
    other free-text field, nested ones included (descriptions, alt text, a site's tagline)."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    parts = []
    for key in hc.SUBJECT_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    main = hc._first_text(tool_input)
    if main:
        parts.append(main)
    for _field, text in hc.free_text_fields(tool_input):
        if text not in parts:
            parts.append(text)
    return "\n".join(parts).strip()


def run(hook_input):
    tool_name = str(hook_input.get("tool_name") or "")
    tool_input = hook_input.get("tool_input") or {}

    import pre_send
    data_dir = hc.find_data_dir()
    text = page_text(tool_input)
    if data_dir is None:
        folder_problem = hc.missing_folder_message(SETUP_FIRST)
        if folder_problem != SETUP_FIRST:
            # A folder exists but can't be found: its approvals can't be checked, so hold.
            hc.block(folder_problem)
        # Never set up, so no level has been chosen yet: private details still stop the page.
        if text and pre_send.sensitive_findings("page", text, ""):
            hc.block(PRIVATE_DETAILS)
        # Nothing forced (rule 9): the person at the keyboard decides. This may not be an insurance site at all.
        hc.ask(NOT_SET_UP_ASK)

    # The agent's own level for private details applies (D60): off skips it, warn needs an as-written approval.
    hits = pre_send.sensitive_findings("page", text, "", data_dir) if text else []
    if any(r["severity"] in pre_send.HARD_SENSITIVE for r in hits):
        _stop(data_dir, tool_name, "SENSITIVE_DATA", PRIVATE_DETAILS)

    from insured_os.compliance import approvals
    has_copy = any(isinstance(value, str) and value.strip() for key, value in tool_input.items()
                   if key.lower() in _PAGE_COPY_KEYS)
    has_copy = has_copy or any(
        key.rsplit(".", 1)[-1].lower() in _PAGE_COPY_KEYS and value.strip()
        for key, value in hc.free_text_fields(tool_input))
    record = (approvals.find_pass(data_dir, "page", "audience", text) if has_copy
              else approvals.find_any_pass(data_dir, "page", "audience"))
    if not record:
        _stop(data_dir, tool_name, "NOT_APPROVED", NEEDS_PAGE_CHECK)
    if hits and not (record.get("as_written") is True
                     and "SENSITIVE_DATA" in (record.get("acked_warnings") or [])):
        _stop(data_dir, tool_name, "SENSITIVE_DATA", PRIVATE_DETAILS)
    if approvals.consume(data_dir, "page", "audience", record_id=record.get("id"),
                         details={"tool_use_id": str(hook_input.get("tool_use_id") or ""), "tool": tool_name,
                                  "send_channel": "page"}) is None:
        _stop(data_dir, tool_name, "ALREADY_USED", ALREADY_USED)
    hc.ask(CONFIRM_PAGE)


HOOK_TIMEOUT = 30  # seconds, as in hooks/hooks.json


def main():
    hc.start_deadline(HOOK_TIMEOUT - 6)
    try:
        hook_input = hc.read_hook_input()
        run(hook_input)
    except SystemExit:
        raise
    except BaseException as exc:  # fail closed
        hc.block(hc.unreadable_file_message(exc, "publish")
                 or PUBLISH_CRASH + " (Details for support: " + type(exc).__name__ + ")")


if __name__ == "__main__":
    main()
