"""PreToolUse hook for browser and computer-use actions.

Insured OS never signs, submits or binds an application, and never pays.
This hook is the hard stop behind that rule.

1. Any action whose words (button label, selector, element description,
   typed text, menu item, the action summary, script code) say sign,
   e-sign, signature, submit, bind, authorize, pay, purchase, place order,
   confirm payment, finalize application and the like is blocked. "Sign in",
   "sign up", "sign out" and "log in" are fine.

   Labels written run together ("SUBMITAPP", "submitapplication") count too.
   A javascript: address is always blocked.

2. On a known e-app site, or while an e-app session is open (logs/.eapp-session in the
   data folder; case-runner writes it at the start of an e-app and, at the
   end, writes "status: closed" into it, because Cowork may not allow
   deleting files), the hook is stricter:
     - "approve", "I agree", "accept and continue", "lock", "attest" and
       "certify" are final-step words too and are blocked, and so is a
       button that is only "Complete", "Accept", "Enroll now", "Apply now"
       or "Check out" ("Send to underwriting", "Issue policy" and
       "Checkout" are blocked everywhere);
     - going to an address whose path or query says submit, sign, bind or
       pay is blocked;
     - a click, Enter key or script with no readable words at all, and a
       checkbox or radio button ticked by reference with no label (the
       usual "I agree to sign electronically" box), ask the person at the
       keyboard to confirm it isn't a sign, submit, bind or payment step
       ("ask" decision);
     - a click that comes with an action summary is judged on those words
       (the summary is Claude's own description of the click).
   A session file that says closed, or that hasn't been touched for 12
   hours, counts as no session.
   Outside a known site or session, unreadable clicks go through. A labeled
   send button asks for confirmation in any mode when setup has a data folder.

Plain limit, said out loud: a click by screen position, or a key press like
Enter, carries no words, so no script can read what it does. Inside a
session the hook asks the person at the keyboard; outside a session it goes
through. case-runner's own rules are the guard there.

Fails closed: any error blocks the action with a plain reason.
Run through the launcher: scripts/run scripts/hooks/pre_eapp_action.py
"""

import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_common as hc  # noqa: E402
from eapp_sites import looks_like_eapp  # noqa: E402

SESSION_FILE = ".eapp-session"
SESSION_STALE_HOURS = 12
LAST_URL_FILE = ".browser-last-url"
URL_KEYS = {"url", "page_url", "current_url", "tab_url", "href"}

BLOCK_MESSAGE = ("I stopped here because this step looks like a sign, submit, bind or payment step "
                 "(I saw \"{word}\"). Insured OS never does those. Please hand over to the agent now: "
                 "they review everything, and they (or the client) sign and submit it themselves.")

ASK_CLICK = ("Insured OS can't read what this click is on, and an e-app is open. "
             "Please check it isn't a sign, submit, bind or payment button before you allow it.")
ASK_KEY = ("This key press could send the form, and an e-app is open. "
           "Please check the page isn't on a sign, submit, bind or payment step before you allow it.")
ASK_CHECKBOX = ("This ticks a box on the e-app page that I can't read, and an e-app is open. "
                "Please check it isn't an agreement to sign, submit, bind or pay before you allow it.")
ASK_SCRIPT = ("This runs a script on the e-app page that may click something I can't read. "
              "Please check it doesn't sign, submit, bind or pay before you allow it.")
ASK_SEND = ("This click sends a message from a web page, where Insured OS can't read the words. "
            "If it's going to a client, lead or recruit, please make sure you've read it and that they haven't asked you to stop.")


def session_file_active(path: Path, now=None) -> bool:
    """True when the session file is there, doesn't say closed, and was touched in the last 12 hours."""
    import re
    try:
        if not path.is_file():
            return False
        age_hours = ((now if now is not None else time.time()) - path.stat().st_mtime) / 3600.0
        if age_hours > SESSION_STALE_HOURS:
            return False
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return True  # it's there but can't be read: stay careful
    for line in text.splitlines():
        line = line.strip().lower()
        if line == "closed" or re.match(r"^(status|state)\s*[:=]\s*(closed|ended|done)\b", line) or \
                re.match(r"^(ended_at|closed_at)\s*[:=]\s*\S", line):
            return False
    return True


def on_eapp_site(data_dir) -> bool:
    if data_dir is None:
        return False
    path = Path(data_dir) / "logs" / LAST_URL_FILE
    try:
        if time.time() - path.stat().st_mtime > SESSION_STALE_HOURS * 3600:
            return False
        return looks_like_eapp(path.read_text(encoding="utf-8").strip(), data_dir)
    except (OSError, UnicodeError):
        return False


def _remember_url(data_dir, url):
    try:
        address = urlsplit(url)
        # Page context needs no credentials, query parameters or fragments.
        host = address.hostname or ""
        saved = urlunsplit((address.scheme, host, address.path, "", "")) if host else ""
        (Path(data_dir) / "logs" / LAST_URL_FILE).write_text(saved + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass


_TICKED = ("true", "checked", "on", "yes", "1", "check", "select", "selected")


def _ticks_unlabeled_box(inp) -> bool:
    """A form_input that sets a checkbox or radio by element reference only, with no label to read."""
    if not inp.get("ref") or hc.element_label(inp).strip():
        return False
    val = inp.get("value")
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in _TICKED


def judge(tool_name, tool_input, session_active, data_dir=None):
    """Return ("allow", "") or ("block", word) or ("ask", message)."""
    ask_message = ""
    site_active = on_eapp_site(data_dir)
    navigated = None
    for act in hc.split_actions(tool_name, tool_input):
        name, action, inp = act["name"], act["action"], act["input"]
        if "navigate" in (name or "").lower() or (action or "").lower() == "navigate":
            url = str(inp.get("url") or inp.get("href") or inp.get("text") or "")
            if hc.is_script_url(url):
                return "block", "javascript:"
            destination_is_eapp = looks_like_eapp(url, data_dir)
            if session_active or site_active or destination_is_eapp:
                checked_url = url
                if not (session_active or site_active):
                    # Opening the signing room is allowed. Keep the rest of
                    # the path and any explicit action in the query or fragment.
                    address = urlsplit(url)
                    path = re.sub(r"^/(?:e[-_]?)?sign(?:ature)?(?=/|$)", "", address.path, count=1, flags=re.I)
                    checked_url = urlunsplit(address._replace(path=path))
                hit = hc.find_blocked_words(hc.url_words(checked_url))
                if hit:
                    return "block", hit
            navigated = url
            site_active = destination_is_eapp
            continue
        kind = hc.classify_action(name, action, inp)
        if kind == "read":
            continue
        if any(hc.is_script_url(str(inp.get(key) or "")) for key in URL_KEYS):
            return "block", "javascript:"
        explicit = [obj[key] for obj in (tool_input, inp) for key in URL_KEYS - {"href"}
                    if isinstance(obj.get(key), str) and obj[key].lower().startswith(("https://", "http://"))]
        current_is_eapp = (any(looks_like_eapp(url, data_dir) for url in explicit) if explicit else site_active)
        strict = session_active or current_is_eapp or looks_like_eapp(str(inp.get("href") or ""), data_dir)
        strings = hc.collect_strings({key: value for key, value in inp.items() if key not in URL_KEYS})
        hit = hc.find_blocked_words(" ".join(strings), session=strict)
        if not hit and strict and kind in ("click", "key", "fill", "other"):
            hit = hc.find_final_label(strings)
        if hit:
            return "block", hit
        summary = str(inp.get("action_summary") or "").strip()
        label = hc.element_label(inp).strip()
        if data_dir is not None and kind == "click" and any(
                hc.SEND_LABEL_RE.fullmatch(hc.normalize_label(value)) for value in (label, summary)):
            ask_message = ASK_SEND
        if not strict or ask_message:
            continue
        if kind == "fill" and _ticks_unlabeled_box(inp):
            ask_message = ASK_CHECKBOX
        elif kind == "click" and not (label or summary):
            ask_message = ASK_CLICK
        elif kind == "key" and hc.key_submits(inp) and not summary:
            ask_message = ASK_KEY
        elif kind == "type" and "\n" in str(inp.get("text") or "") and not summary:
            ask_message = ASK_KEY
        elif kind == "script":
            code = str(inp.get("text") or inp.get("code") or inp.get("function") or inp.get("script") or "")
            if any(t in code for t in (".click", "dispatchEvent", "requestSubmit", ".submit", "keydown",
                                       "KeyboardEvent", "MouseEvent")):
                ask_message = ASK_SCRIPT
    if navigated is not None and data_dir is not None:
        _remember_url(data_dir, navigated)
    if ask_message:
        return "ask", ask_message
    return "allow", ""


def run(hook_input):
    tool_name = str(hook_input.get("tool_name") or "")
    tool_input = hook_input.get("tool_input") or {}
    data_dir = hc.find_data_dir()
    session_active = data_dir is not None and session_file_active(data_dir / "logs" / SESSION_FILE)
    decision, detail = judge(tool_name, tool_input, session_active, data_dir=data_dir)
    if decision == "block":
        hc.block(BLOCK_MESSAGE.format(word=detail))
    if decision == "ask":
        hc.ask(detail)
    hc.allow()


HOOK_TIMEOUT = 15  # seconds, as in hooks/hooks.json


def main():
    hc.start_deadline(HOOK_TIMEOUT - 4, hc.SLOW_EAPP)
    try:
        hook_input = hc.read_hook_input()
        run(hook_input)
    except SystemExit:
        raise
    except BaseException as exc:  # fail closed
        hc.block(hc.EAPP_CRASH + " (Details for support: " + type(exc).__name__ + ")")


if __name__ == "__main__":
    main()
