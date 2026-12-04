"""Shared helpers for the Insured OS hooks.

The hooks run as small scripts before (and after) Claude uses a tool. Every
connector shapes its inputs differently, so all the "where is the text, who
is it going to" guessing lives here in one place, with tests in
tests/hooks/test_hook_common.py.

Standard library only, Python 3.9+.
"""

import html
import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# ---------------------------------------------------------------- messages

SETUP_FIRST = ("Insured OS isn't set up yet, so I can't check this message. "
               "Say 'set up Insured OS' first.")
NEEDS_CHECK = "Run this through the compliance check first. Ask me to check and send it."
SEND_CRASH = ("Something went wrong inside the Insured OS safety check, so I stopped this send to be safe. "
              "Nothing went out. Try again, and if it keeps happening say 'run a system check'.")
EAPP_CRASH = ("Something went wrong inside the Insured OS e-app safety check, so I stopped this click to be safe. "
              "Try again, or hand this step to the agent.")

# ---------------------------------------------------------------- hook I/O


def read_hook_input(stream=None) -> Dict[str, object]:
    """The JSON Claude Code sends on stdin. Raises ValueError if it isn't a JSON object."""
    stream = stream or sys.stdin
    raw = stream.read()
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("hook input is not a JSON object")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        data["tool_input"] = {}
    return data


def block(message: str) -> None:
    """Stop the tool call. Exit 2 blocks a PreToolUse call and shows stderr to Claude."""
    sys.stderr.write(message.strip() + "\n")
    sys.stderr.flush()
    sys.exit(2)


def ask(message: str) -> None:
    """Let the tool call go ahead only if the person at the keyboard says yes."""
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": message.strip(),
        }
    }
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    sys.exit(0)


def allow() -> None:
    sys.exit(0)


def now_utc() -> str:
    """The real clock in UTC with a Z, seconds precision: what every log line's timestamp holds."""
    try:
        from insured_os import records
        return records.utc_stamp()
    except Exception:  # noqa: BLE001  same format, without the records module
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def missing_folder_message(default: str = SETUP_FIRST) -> str:
    """What to say when the data folder can't be found: more than one folder, a damaged pointer,
    a moved folder, or not set up yet. Falls back to the default words."""
    try:
        from insured_os import paths
        msg = paths.missing_folder_message()
    except Exception:  # noqa: BLE001
        msg = None
    if not msg or msg.startswith("Insured OS isn't set up yet"):
        return default  # same meaning, in words that fit this hook
    return msg


def unreadable_file_message(exc: BaseException, what: str = "send") -> str:
    """Plain words for a safety file that can't be read (records.UnreadableFileError): its reason and fix.
    Empty when the error isn't one of those."""
    reason = str(getattr(exc, "reason", "") or "").strip()
    fix = str(getattr(exc, "fix", "") or "").strip()
    if not (reason or fix):
        return ""
    nothing = "Nothing went out." if what == "send" else ("Nothing went live." if what == "publish" else "")
    return ("I stopped this " + what + " because I can't read a file Insured OS needs to check it. "
            + " ".join(x for x in (reason, fix, nothing) if x))


def iso_with_offset(dt: Optional[datetime] = None) -> str:
    """A time as ISO with its zone offset. Kept for older callers; log lines use checked_for_text."""
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.replace(microsecond=0).isoformat()


def agent_zone(data_dir) -> str:
    """The agent's own time zone (profile time_zone, else their home state's). "" when unknown."""
    if data_dir is None:
        return ""
    try:
        from insured_os.compliance import rules as rules_mod
        return rules_mod.agent_home_zone(data_dir) or ""
    except Exception:  # noqa: BLE001
        return ""


def zone_for_state(data_dir, state: str = "", time_zone: str = "") -> str:
    """The person's time zone (their own, else their state's), else the agent's. "" when none is known."""
    if time_zone:
        return time_zone
    if state:
        try:
            from insured_os.compliance import rules as rules_mod
            zones = rules_mod.zones_for(rules_mod.load_rules(data_dir), state)
            if zones:
                return zones[0]
        except Exception:  # noqa: BLE001
            pass
    return agent_zone(data_dir)


def checked_for_text(dt: Optional[datetime] = None, data_dir=None, zone: str = "") -> str:
    """The compliance log's checked_for: the time in the person's local time with its offset
    (2026-11-16T14:00:00-05:00), written by the compliance engine's own checked_for_stamp so the hooks and
    the check always write one format. zone: the person's, else the agent's own. With no zone known at all,
    UTC written +00:00 (never Z)."""
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc).replace(microsecond=0)
    zone = zone or agent_zone(data_dir)
    try:
        from insured_os.compliance import engine as _engine
        stamp = _engine.checked_for_stamp(dt, zone)
        if stamp:
            return stamp
    except Exception:  # noqa: BLE001  the engine can't load: still one shape
        pass
    return dt.isoformat(timespec="seconds")


# ---------------------------------------------------------------- a deadline of our own

SLOW_EAPP = ("The Insured OS e-app safety check took too long, so I stopped this step to be safe. "
             "Try again, or hand this step to the agent.")
SLOW_FOLDER = ("Your Insured OS folder is taking too long to read, so I stopped this to be safe. Nothing went out. "
               "If it's in Google Drive, make the folder available offline, then try again.")


def start_deadline(seconds: float, message: str = SLOW_FOLDER) -> Optional[threading.Timer]:
    """Block (exit 2) on our own before Claude's hook timeout kills us.

    A hook that Claude kills for running too long counts as a non-blocking error, so the
    tool call would go ahead unchecked. This timer stops it first. INSURED_OS_HOOK_DEADLINE
    (seconds) overrides the default, for tests and very slow folders.
    """
    try:
        seconds = float(os.environ.get("INSURED_OS_HOOK_DEADLINE") or seconds)
    except ValueError:
        pass
    if seconds <= 0:
        return None

    def _fire():
        try:
            sys.stderr.write(message.strip() + "\n")
            sys.stderr.flush()
        finally:
            os._exit(2)

    timer = threading.Timer(seconds, _fire)
    timer.daemon = True
    timer.start()
    return timer


def find_data_dir() -> Optional[Path]:
    from insured_os import paths  # imported late so an import problem is caught by the caller
    return paths.find_data_folder()


def tool_segment(tool_name: str) -> str:
    """The tool's own name: the part after the last "__" (mcp__server__tool -> tool)."""
    return str(tool_name or "").rsplit("__", 1)[-1]


# ---------------------------------------------------------------- send tools: what kind of message

# Tools that send to people inside the agency or to an AI helper, not to a
# client, recruit or the public. The matcher in hooks/hooks.json leaves
# these out too; this list is the second line of defense.
INTERNAL_SERVERS = ("slack", "lovable", "notion", "heygen", "higgsfield", "descript", "figma", "gamma",
                    "magnific", "github", "linear", "jira", "asana", "clickup")

LINKEDIN_HINTS = ("linkedin", "supergrow")


# Tools on those servers that still put something in front of the public. These are never internal.
PUBLIC_ON_INTERNAL = re.compile(r"tiktok|youtube|instagram|facebook|publish", re.IGNORECASE)


def is_internal_tool(tool_name: str) -> bool:
    server = str(tool_name or "").lower().rsplit("__", 1)[0].split("__")[-1]
    provider = next((name for name in INTERNAL_SERVERS if server == name or (
        server.startswith(("claude_ai_", "plugin_")) and server.endswith("_" + name))), None)
    if provider is None and any(name in _words(server) for name in ("composio", "zapier", "rube")):
        action_words = _words(tool_segment(tool_name))
        if action_words and action_words[0] in INTERNAL_SERVERS:
            provider = action_words[0]
    if provider is None:
        return False
    try:
        folder = find_data_dir()
        if folder is not None:
            with (folder / "settings.json").open(encoding="utf-8") as f:
                fragments = json.load(f).get("client_message_tools", [])
            if isinstance(fragments, list) and any(isinstance(fragment, str) and fragment.strip()
                                                  and any(fragment.strip().lower() in name for name in (server, provider))
                                                  for fragment in fragments):
                return False
    except (OSError, AttributeError, ValueError):
        pass
    return not PUBLIC_ON_INTERNAL.search(tool_segment(tool_name))


# Tools known to save a draft only, by server and tool (Supergrow's create_post and update_post make or
# change a draft; publishing is publish_post, queue_post or schedule_post).
KNOWN_DRAFT_TOOLS = (
    re.compile(r"supergrow.*__(?:create|update)_post$", re.IGNORECASE),
)
DRAFT_VERBS = {"create", "save", "update", "compose", "write", "new", "add", "edit"}
SENDING_WORDS = {"send", "sends", "publish", "schedule", "scheduled", "queue", "broadcast", "forward", "submit",
                 "deliver", "release"}


def _words(seg: str) -> List[str]:
    seg = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(seg or ""))
    return [w for w in re.split(r"[^A-Za-z0-9]+", seg.lower()) if w]


def is_draft_only_tool(tool_name: str) -> bool:
    """True for tools that only save a draft (create_draft, save_email_draft, drafts_create).

    It has to say draft, its verb has to be create, save, update, compose or write, and nothing in
    its name may send, publish, schedule, queue or broadcast: publish_post_draft, send_email_draft and
    send_draft are all checked like any send.
    """
    name = str(tool_name or "")
    if any(rx.search(name) for rx in KNOWN_DRAFT_TOOLS):
        return True
    words = _words(tool_segment(name))
    if not words or not ({"draft", "drafts"} & set(words)):
        return False
    if SENDING_WORDS & set(words) or words[0] == "post":
        return False
    if words[0] in DRAFT_VERBS or (words[0] in ("draft", "drafts") and len(words) > 1 and words[1] in DRAFT_VERBS):
        return True
    # An app name in front (Composio style GMAIL_CREATE_EMAIL_DRAFT): the verb comes second.
    return len(words) > 2 and words[1] in DRAFT_VERBS


def channel_for(tool_name: str, tool_input: Dict[str, object]) -> str:
    """sms | email | whatsapp | post | linkedin | message (unknown kind of message)."""
    name = str(tool_name or "").lower()
    if any(h in name for h in LINKEDIN_HINTS):
        return "linkedin"
    # Some CRMs (GoHighLevel style) say the kind of message in a "type" field.
    kind = ""
    for key in ("type", "message_type", "messageType", "channel"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            kind = val.strip().lower()
            break
    if kind:
        if "whatsapp" in kind:
            return "whatsapp"
        if kind in ("sms", "text", "mms") or "sms" in kind:
            return "sms"
        if "email" in kind or kind == "mail":
            return "email"
    words = set(_words(tool_segment(tool_name)))
    if "whatsapp" in name:
        return "whatsapp"
    if re.search(r"voice[_-]?mail|ringless|(^|[_-])rvm($|[_-])", name):
        return "voicemail"
    if words & {"call", "calls", "dial"} and not words & {"callback", "recall"}:
        return "call"
    if re.search(r"gmail|outlook|e-?mail|(^|[_-])mail", name):
        return "email"
    if re.search(r"sms|mms|(^|[_-])texts?($|[_-])|text[_-]?message|twilio", name):
        return "sms"
    if words & {"ad", "ads", "adset", "adsets", "adcreative", "adcreatives"} or re.search(r"ad[_-]?(creative|set|group)", name):
        return "ad"
    if re.search(r"scheduledpost|post|publish|tweet|social|review|comment|video|reel|story|stories|short|media|"
                 r"youtube|instagram|facebook|tiktok|pinterest|threads", name):
        return "post"
    return "message"


# Tools that put a person into an automated sequence, workflow or campaign. What those send later is set
# in the other tool, so nothing here can check it at the moment it goes out.
_ENROLL_RE = re.compile(r"(?:^|[_-])(?:enroll|add|subscribe|push|trigger|start)(?:[_-][a-z0-9]+){0,4}[_-]?"
                        r"(?:sequences?|workflows?|campaigns?|cadences?|drips?|automations?|journeys?)$")


def is_enrollment_tool(tool_name: str) -> bool:
    seg = "_".join(_words(tool_segment(tool_name)))
    return bool(_ENROLL_RE.search("_" + seg))


# ---------------------------------------------------------------- action runners (Composio, Zapier)

_RUNNER_SERVER_RE = re.compile(r"composio|zapier", re.IGNORECASE)
_RUNNER_TOOL_RE = re.compile(r"execute|run[_-]?action|write[_-]?action", re.IGNORECASE)
_RUNNER_NAME_KEYS = ("tool_slug", "toolSlug", "slug", "action", "action_name", "actionName", "action_slug",
                     "tool", "tool_name", "toolName", "app_action", "appAction", "operation", "operation_id",
                     "operationId", "name")
_RUNNER_ARG_KEYS = ("arguments", "args", "params", "parameters", "input", "inputs", "tool_input", "data", "payload")


def is_action_runner(tool_name: str) -> bool:
    """A Composio or Zapier tool that runs another app's action named in its input (COMPOSIO_MULTI_EXECUTE_TOOL,
    execute_zapier_write_action). Read-only runners don't count."""
    name = str(tool_name or "")
    seg = tool_segment(name)
    upper = seg.upper()
    return bool("MULTI_EXECUTE" in upper or "EXECUTE_TOOL" in upper
                or seg.lower() in ("call_operation", "run_action")
                or (_RUNNER_SERVER_RE.search(name) and _RUNNER_TOOL_RE.search(seg) and not re.search(r"read", seg, re.I)))


def _as_obj(value):
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def runner_actions(tool_input: Dict[str, object]) -> List[Dict[str, object]]:
    """The actions a runner call will run: [{"name": "GMAIL_SEND_EMAIL", "input": {...}}]. [] when none can be read."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    out: List[Dict[str, object]] = []
    lists = []
    for key in ("tools", "actions", "steps", "calls", "tool_calls"):
        val = _as_obj(tool_input.get(key))
        if isinstance(val, list):
            if not val or any(not isinstance(obj, dict) for obj in val):
                return []
            lists.extend(val)
    for obj in lists or [tool_input]:
        name = ""
        for key in _RUNNER_NAME_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                name = val.strip()
                break
        args = None
        for key in _RUNNER_ARG_KEYS:
            val = _as_obj(obj.get(key))
            if isinstance(val, dict):
                args = val
                break
        if not name or (args is None and any(key in obj for key in _RUNNER_ARG_KEYS)):
            return []
        out.append({"name": name, "input": args if args is not None else {}})
    return out


def send_matcher():
    """The existing send-tool pattern, compiled once."""
    from send_tools import SEND_NAME_RE
    return SEND_NAME_RE


def is_send_action(server_tool_name: str, action: str) -> bool:
    """Would this action, as its own tool, go through the send hook? Case doesn't matter."""
    server = str(server_tool_name or "mcp__runner__x").rsplit("__", 1)[0] or "mcp__runner"
    for form in (action, action.lower(), action.upper()):
        name = server + "__" + re.sub(r"[^A-Za-z0-9_-]", "_", form)
        if send_matcher().search(name):
            return True
    return False


_SEND_WORDS = set(
    "send sms mms text texts message messages email emails mail whatsapp imessage call calls dial voicemail "
    "post posts publish broadcast campaign campaigns envelope envelopes reply forward dm tweet newsletter engagement".split()
)
_READ_WORDS = set(
    "get list search read fetch find count view show lookup load describe query status check preview validate "
    "estimate download export".split()
)
_MESSAGE_FIELD = re.compile(r"body|message|text|content|html", re.I)


def _also_writes(words):
    return any(word == "and" and following in SENDING_WORDS
               for word, following in zip(words, words[1:]))


def classify_tool(tool_name, tool_input) -> str:
    """Classify a connector action before importing the compliance engine."""
    if is_action_runner(tool_name):
        return "runner"
    if is_internal_tool(tool_name):
        return "internal"
    if is_draft_only_tool(tool_name) or is_saved_draft_only(tool_name, tool_input):
        return "draft"
    if is_enrollment_tool(tool_name):
        return "enrollment"
    words = _words(tool_segment(tool_name))
    if words and words[0] in _READ_WORDS and not _also_writes(words):
        return "read"
    if send_matcher().search(tool_name):
        return "send"
    if {"publish", "deploy"} & set(words) and dedicated_site_matcher().search(tool_name):
        return "other"  # The separate site-publish hook handles this call.
    if _SEND_WORDS.intersection(words) or _also_writes(words):
        return "send"
    if any(r["kind"] in ("phone", "email") for r in extract_recipients(tool_input)):
        for key, value in free_text_fields(tool_input):
            if _MESSAGE_FIELD.search(key) and len(html_to_text(value).split()) >= 10:
                return "send"
    return "other"


# Record-keeping actions. A phone number beside a short note here is a file update, not a message.
_RECORD_WORDS = set("update upsert add log save set tag note edit patch delete remove archive merge import sync "
                    "create".split())


def short_message_to_person(tool_name, tool_input) -> bool:
    """An unfamiliar action that carries a phone or email and a few words to say.

    classify_tool calls these "other" (too short to be sure it's a message). The send hook
    still uses this to honour a stop before letting one through.
    """
    words = _words(tool_segment(tool_name))
    if words and words[0] in _RECORD_WORDS:
        return False
    if not any(r["kind"] in ("phone", "email") for r in extract_recipients(tool_input)):
        return False
    return any(_MESSAGE_FIELD.search(key) and html_to_text(value).strip()
               for key, value in free_text_fields(tool_input))


def dedicated_site_matcher():
    data = json.loads((SCRIPTS_DIR.parent / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    return re.compile(next(group["matcher"] for group in data["hooks"]["PreToolUse"]
                           if group["hooks"][0]["command"].endswith("/pre_site_publish.py")))


def unwrap_runner(tool_name: str, tool_input: Dict[str, object]):
    """For an action runner: (name, input, problem) for the one send it runs.

    name is "" when it runs no send (a lookup, say); problem is a plain reason when it can't be read or runs
    more than one send at once. For any other tool: (tool_name, tool_input, "").
    """
    if not is_action_runner(tool_name):
        return tool_name, tool_input, ""
    actions = runner_actions(tool_input)
    if not actions:
        return tool_name, tool_input, ("I can't tell which action this runs, so I can't check it. Name the action "
                                       "(its tool_slug) and give its arguments, then try again.")
    server = str(tool_name).rsplit("__", 1)[0]
    sends = []
    internal_candidate = None
    for a in actions:
        action = str(a["name"])
        name = server + "__" + re.sub(r"[^A-Za-z0-9_-]", "_", action)
        kind = classify_tool(name, a["input"])
        if kind == "runner":
            return tool_name, tool_input, "I can't check a runner inside another runner. Run the action directly."
        # Runner action slugs put the toolkit name before the read action.
        slug_words = _words(action)
        if len(slug_words) > 1 and dedicated_site_matcher().search(
                "mcp__" + slug_words[0] + "__" + "_".join(slug_words[1:])):
            return tool_name, tool_input, "Use the website publish tool directly so the page can be confirmed."
        if (kind != "enrollment" and len(slug_words) > 1 and slug_words[1] in _READ_WORDS
                and not _also_writes(slug_words[1:])):
            continue
        if kind in ("send", "enrollment"):
            sends.append((name, a["input"]))
        elif kind == "internal" and is_send_action(tool_name, action):
            internal_candidate = name, a["input"]
    if not sends:
        if internal_candidate:
            return (*internal_candidate, "")
        return "", tool_input, ""
    if len(sends) > 1:
        return tool_name, tool_input, ("This runs more than one send in one go, and each one needs its own check. "
                                       "Send them one at a time.")
    return (*sends[0], "")


def linkedin_auto_publish(tool_name: str, tool_input: Dict[str, object]) -> bool:
    """True if this call would put something on LinkedIn without the agent pressing send.

    Covers LinkedIn tools and social schedulers (Metricool style) with a
    linkedin provider. A Metricool post with autoPublish false only pings the
    agent's phone so they publish by hand, and a draft publishes nothing, so
    neither counts.
    """
    if channel_for(tool_name, tool_input) == "linkedin":
        return True
    info = _info_obj(tool_input)
    if not info:
        return False
    providers = info.get("providers") or []
    networks = []
    if isinstance(providers, list):
        for p in providers:
            if isinstance(p, dict):
                networks.append(str(p.get("network", "")).lower())
            elif isinstance(p, str):
                networks.append(p.lower())
    if "linkedin" not in networks:
        return False
    if _truthy(info.get("draft")):
        return False
    if "autoPublish" in info and not _truthy(info.get("autoPublish")):
        return False
    return True


def is_saved_draft_only(tool_name: str, tool_input: Dict[str, object]) -> bool:
    """A call that only saves a draft: Metricool info.draft true, or a TikTok upload to the drafts folder."""
    name = str(tool_name or "").lower()
    action = tool_segment(name)
    if (action == "tiktok_prepare_publish" and "higgsfield" in name.rsplit("__", 1)[0].split("__")[-1]
            and str(tool_input.get("mode") or "").strip().upper() == "UPLOAD_TO_DRAFT"):
        return True
    if action in ("createscheduledpost", "updatescheduledpost") and "metricool" in name.rsplit("__", 1)[0].split("__")[-1]:
        info = _info_obj(tool_input)
        return bool(info) and _truthy(info.get("draft"))
    return False


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def _info_obj(tool_input: Dict[str, object]) -> Dict[str, object]:
    """Metricool sends the post as a JSON string in "info". Return it as a dict ({} if absent)."""
    info = tool_input.get("info")
    if isinstance(info, dict):
        return info
    if isinstance(info, str) and info.strip().startswith("{"):
        try:
            parsed = json.loads(info)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


# ---------------------------------------------------------------- send tools: text and recipients

TEXT_KEYS = ("body", "message", "text", "content", "forwardText", "forward_text", "caption", "msg",
             "plain_text", "plainText", "text_body", "textBody", "description", "script", "first_message",
             "firstMessage", "first_sentence", "firstSentence", "voicemail_message", "voicemailMessage")
HTML_KEYS = ("htmlBody", "html_body", "html", "bodyHtml", "body_html")
SUBJECT_KEYS = ("subject", "title")
NESTED_KEYS = ("message", "data", "payload", "email", "sms", "post")
RECIPIENT_KEYS = ("to", "cc", "bcc", "recipient", "recipients", "phone", "phone_number", "phoneNumber",
                  "to_number", "toNumber", "number", "email", "email_address", "emailAddress", "to_email",
                  "toEmail", "contactId", "contact_id", "person_id", "personId", "recipient_email",
                  "recipientEmail", "recipient_phone", "recipientPhone", "to_phone", "toPhone", "to_address",
                  "toAddress", "extra_recipients", "extraRecipients", "customer", "customer_number",
                  "customerNumber", "destination", "destination_number", "destinationNumber")
ID_KEYS = ("contactId", "contact_id", "person_id", "personId")

# Where send tools put a planned send time. "date" only counts on a scheduling tool (Metricool's
# createScheduledPost), where it is the publish time.
SCHEDULE_KEYS = ("send_at", "sendAt", "scheduled_at", "scheduledAt", "schedule_at", "scheduleAt",
                 "scheduled_time", "scheduledTime", "schedule_time", "scheduleTime", "send_time", "sendTime",
                 "publish_at", "publishAt", "publication_date", "publicationDate", "post_at", "postAt",
                 "scheduled_for", "scheduledFor", "deliver_at", "deliverAt")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TAG_RE = re.compile(r"<[^>]+>")


def html_to_text(value: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", value)
    text = _TAG_RE.sub(" ", text)
    return html.unescape(text)


def same_words(a: str, b: str) -> bool:
    """True when two texts say the same thing once case and spacing are set aside (the approval's rule)."""
    return " ".join(str(a or "").split()).lower() == " ".join(str(b or "").split()).lower()


def _ci_get(obj: Dict[str, object], key: str):
    """obj[key], or the same key in another case (Twilio's "Body" and "To")."""
    if not isinstance(obj, dict):
        return None
    if key in obj:
        return obj.get(key)
    low = key.lower()
    for k, v in obj.items():
        if isinstance(k, str) and k.lower() == low:
            return v
    return None


def _plain_and_html(obj: Dict[str, object]):
    plain = html_val = ""
    for key in TEXT_KEYS:
        val = _ci_get(obj, key)
        if isinstance(val, str) and val.strip():
            plain = val
            break
    for key in HTML_KEYS:
        val = _ci_get(obj, key)
        if isinstance(val, str) and val.strip():
            html_val = val
            break
    return plain, html_val


def _first_text(obj: Dict[str, object]) -> str:
    plain, html_val = _plain_and_html(obj)
    return plain or (html_to_text(html_val) if html_val else "")


def _all_strings(obj: Dict[str, object]) -> List[str]:
    """Every text-bearing field (plain, HTML as text, subject), top level and one level down."""
    out: List[str] = []
    for container in [obj] + [obj.get(k) for k in NESTED_KEYS if isinstance(obj.get(k), dict)]:
        for key in TEXT_KEYS + SUBJECT_KEYS:
            val = _ci_get(container, key)
            if isinstance(val, str) and val.strip():
                out.append(val)
        for key in HTML_KEYS:
            val = _ci_get(container, key)
            if isinstance(val, str) and val.strip():
                out.append(html_to_text(val))
    return out


# ---------------------------------------------------------------- every free-text field (titles, alt text, ...)

# A key whose last word is one of these holds an id, an address, a setting or a time, never public words.
_SAFE_KEY_WORDS = {
    "id", "ids", "uuid", "guid", "key", "keys", "token", "slug", "sid", "url", "urls", "uri", "link", "links", "href",
    "src", "path", "filename", "mime", "mimetype", "encoding", "type", "types", "kind", "mode", "status", "format",
    "network", "networks", "provider", "providers", "privacy", "visibility", "category", "categories", "language",
    "lang", "locale", "timezone", "zone", "tz", "date", "time", "datetime", "timestamp", "at", "color", "colour",
    "size", "width", "height", "duration", "milliseconds", "seconds", "from", "to", "sender", "name", "purpose",
    "channel", "priority", "version", "hash", "level", "option", "options", "payer", "beneficiary", "callback",
    "method", "action", "instructions", "summary",
}
# Whole subtrees that are never public words of their own: who it goes to, and attachments (asked about apart).
_SKIP_TREES = {k.lower() for k in RECIPIENT_KEYS} | {"attachments", "attachment", "files", "file", "from",
                                                     "sender", "reply_to", "replyto", "headers"}
_URLISH_RE = re.compile(r"^(?:(?:https?|ftp|s3|gs)://|www\.|data:|mailto:)\S*$", re.IGNORECASE)


def _safe_key(key: str) -> bool:
    words = _words(key)
    return bool(words) and (words[-1] in _SAFE_KEY_WORDS or "".join(words) in _SAFE_KEY_WORDS)


def free_text_fields(tool_input, path: str = "", depth: int = 0) -> List[tuple]:
    """Every string in a tool call that could be public words: [(field path, text)], HTML read as text.

    Looks inside nested objects, lists and fields that hold JSON as a string (Metricool's "info"). Leaves
    out ids, addresses, links, settings, times, who it goes to and attachments.
    """
    out: List[tuple] = []
    if depth > 8:
        return out
    obj = _as_obj(tool_input)
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k)
            if key.lower() in _SKIP_TREES or (_safe_key(key) and not isinstance(_as_obj(v), (dict, list))):
                continue
            out.extend(free_text_fields(v, (path + "." if path else "") + key, depth + 1))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(free_text_fields(v, "%s[%d]" % (path, i), depth + 1))
    elif isinstance(obj, str):
        t = obj.strip()
        if not t or _URLISH_RE.match(t) or (" " not in t and len(t) > 60):
            return out  # links, and long tokens with no spaces (file contents, ids)
        if re.search(r"<[A-Za-z/][^>]*>", t):
            t = html_to_text(t).strip()
        if t:
            out.append((path, t))
    return out


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _word_count(text: str) -> int:
    return len([w for w in str(text or "").split() if re.search(r"[A-Za-z]", w)])


# Any key that sounds like a send time or a delay. A key that also says type, mode, id, zone and the like
# describes the schedule rather than giving its time, so it's skipped.
_SCHED_KEY_RE = re.compile(r"schedul|send_?(?:at|time|on|date)|deliver(?:y)?_?(?:at|time|date)|publish_?(?:at|time|date)|"
                           r"publication_?date|post_?(?:at|time)|scheduled_?for|delay|send_?after|go_?live", re.I)
_SCHED_SKIP_RE = re.compile(r"(?:type|mode|kind|status|enabled|active|id|ids|zone|tz|name|label|title|note|notes|"
                            r"description|count|repeat|recurr\w*|frequency|interval|rule)$", re.I)
_NOW_WORDS = ("now", "immediately", "immediate", "asap", "right away", "right now", "instant", "instantly")
_ZONE_KEYS = ("timezone", "timeZone", "time_zone", "tz", "zone")
_ZONE_ABBR = {"est": "America/New_York", "edt": "America/New_York", "et": "America/New_York",
              "cst": "America/Chicago", "cdt": "America/Chicago", "ct": "America/Chicago",
              "mst": "America/Denver", "mdt": "America/Denver", "mt": "America/Denver",
              "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
              "akst": "America/Anchorage", "akdt": "America/Anchorage", "hst": "Pacific/Honolulu",
              "utc": "UTC", "gmt": "UTC", "z": "UTC"}
_US_TIME_RE = re.compile(
    r"^(?:(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{2,4})|(?P<Y>\d{4})-(?P<M>\d{1,2})-(?P<D>\d{1,2}))"
    r"(?:[\sT,@]+(?:at\s+)?(?P<h>\d{1,2})(?::(?P<min>\d{2}))?(?::(?P<s>\d{2}))?\s*(?P<ap>[ap]\.?\s?m\.?)?)?"
    r"\s*(?P<z>[A-Za-z]{1,5}|[A-Za-z]+/[A-Za-z_]+)?$", re.I)
_DELAY_UNITS = {"second": 1, "seconds": 1, "secs": 1, "sec": 1, "s": 1, "minute": 60, "minutes": 60, "mins": 60,
                "min": 60, "m": 60, "hour": 3600, "hours": 3600, "hrs": 3600, "hr": 3600, "h": 3600,
                "day": 86400, "days": 86400, "d": 86400}


def _key_words(key: str) -> List[str]:
    return _words(str(key or ""))


def _localize(dt: datetime, zone: str) -> datetime:
    """A time with no zone, given a zone name or a US abbreviation: as aware UTC. Unknown zone: left naive."""
    zone = str(zone or "").strip()
    if dt.tzinfo is not None or not zone:
        return dt
    zone = _ZONE_ABBR.get(zone.lower(), zone)
    if zone == "UTC":
        return dt.replace(tzinfo=timezone.utc)
    try:
        from insured_os.compliance import timekeeping as tk
        if not tk.zone_available(zone) and "/" not in zone:
            return dt
        out, _exact = tk.from_local(dt, zone)
        return out
    except Exception:  # noqa: BLE001  an unknown zone leaves the time naive (read as their local time)
        return dt


def _epoch(value) -> Optional[datetime]:
    digits = str(value).strip()
    if isinstance(value, float) and not float(value).is_integer():
        digits = str(int(value))
    if not re.fullmatch(r"\d{9,13}(?:\.\d+)?", digits):
        return None
    num = float(digits)
    if len(digits.split(".")[0]) >= 12:
        num = num / 1000.0  # milliseconds (what most JavaScript APIs use)
    try:
        return datetime.fromtimestamp(num, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_send_time(value, zone: str = "", now: Optional[datetime] = None, delay_unit: str = ""):
    """Read one schedule value. Returns ("now", None), ("at", datetime) or ("bad", None).

    Reads ISO times (with or without a zone), epoch seconds and milliseconds, RFC 2822 dates
    ("Mon, 16 Nov 2026 08:00:00 GMT"), US forms ("11/16/2026 3:00 AM", with an optional zone like EST),
    {"dateTime", "timezone"} and {"at": ...} shapes, and delays ({"minutes": 600}, or a number when the key
    says its unit). A time with no zone comes back naive: the compliance check reads it as the person's
    local time.
    """
    now = now or datetime.now(timezone.utc)
    if value is None or value is False or value is True or value == "" or value == {} or value == []:
        return "none", None
    if delay_unit:
        try:
            amount = float(value if not isinstance(value, dict) else value.get("value"))
        except (TypeError, ValueError):
            amount = None
        if isinstance(value, dict):
            delay_unit = str(value.get("unit") or value.get("units") or delay_unit).strip().lower()
        secs = _DELAY_UNITS.get(delay_unit)
        if amount is None or secs is None or amount < 0:
            return "bad", None
        return ("now", None) if amount == 0 else ("at", now + timedelta(seconds=amount * secs))
    if isinstance(value, dict):
        z = next((str(value.get(k)) for k in _ZONE_KEYS if value.get(k)), "") or zone
        for k in ("dateTime", "datetime", "date_time", "at", "time", "when", "timestamp", "send_at", "sendAt",
                  "scheduled_at", "scheduledAt", "date"):
            if value.get(k) not in (None, ""):
                return parse_send_time(value.get(k), z, now)
        for unit_key in ("seconds", "minutes", "hours", "days"):
            if value.get(unit_key) not in (None, ""):
                return parse_send_time(value.get(unit_key), now=now, delay_unit=unit_key)
        if value.get("delay") not in (None, ""):
            unit = str(value.get("unit") or value.get("units") or "").strip().lower()
            return parse_send_time(value.get("delay"), now=now, delay_unit=unit) if unit else ("bad", None)
        if value.get("value") not in (None, "") and (value.get("unit") or value.get("units")):
            return parse_send_time(value, now=now, delay_unit="s")
        if any(value.get(k) is False for k in ("enabled", "active", "scheduled")):
            return "none", None
        return "bad", None
    if isinstance(value, (int, float)):
        dt = _epoch(value)
        return ("at", dt) if dt else ("bad", None)
    raw = str(value).strip()
    if raw.lower() in _NOW_WORDS:
        return "now", None
    dt = _epoch(raw)
    if dt:
        return "at", dt
    iso = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw
    try:
        dt = datetime.fromisoformat(iso.replace(" ", "T", 1) if "T" not in iso else iso)
        return "at", _localize(dt, zone)
    except ValueError:
        pass
    m = _US_TIME_RE.match(raw)
    if m and m.group("h"):
        try:
            if m.group("Y"):
                y, mo, d = int(m.group("Y")), int(m.group("M")), int(m.group("D"))
            else:
                y, mo, d = int(m.group("y")), int(m.group("m")), int(m.group("d"))
                y = y + 2000 if y < 100 else y
            h, mi, se = int(m.group("h")), int(m.group("min") or 0), int(m.group("s") or 0)
            ap = (m.group("ap") or "").lower().replace(".", "").replace(" ", "")
            if ap:
                if not 1 <= h <= 12:
                    return "bad", None
                h = (0 if h == 12 else h) + (12 if ap == "pm" else 0)
            dt = datetime(y, mo, d, h, mi, se)
        except ValueError:
            return "bad", None
        z = m.group("z") or zone
        if m.group("z") and m.group("z").lower() not in _ZONE_ABBR and "/" not in m.group("z"):
            return "bad", None
        return "at", _localize(dt, z)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            return "at", _localize(dt, zone)
    except (TypeError, ValueError, IndexError):
        pass
    return "bad", None


def _delay_unit(key: str) -> Optional[str]:
    """For a delay key, its unit ("minutes" for delay_minutes); "" for a bare "delay"; None if not a delay."""
    words = _key_words(key)
    if "delay" not in words and not ("send" in words and "after" in words):
        return None
    for w in words:
        if w in _DELAY_UNITS:
            return w
    return ""


def _schedule_candidates(tool_name: str, tool_input: Dict[str, object]):
    """(key, value, zone) for every key that gives a send time or a delay, top level, in Metricool's info,
    and one level down."""
    info = _info_obj(tool_input)
    containers = [tool_input, info] + [tool_input.get(k) for k in NESTED_KEYS + ("options", "settings", "delivery")
                                         if isinstance(tool_input.get(k), dict)]
    seen = set()
    for obj in containers:
        if not isinstance(obj, dict) or id(obj) in seen:
            continue
        seen.add(id(obj))
        zone = next((str(obj.get(k)) for k in _ZONE_KEYS if isinstance(obj.get(k), str) and obj.get(k).strip()), "")
        for key, val in obj.items():
            if not isinstance(key, str) or not _SCHED_KEY_RE.search(key) or _SCHED_SKIP_RE.search(key):
                continue
            yield key, val, zone
    if re.search(r"schedul", tool_segment(tool_name), re.IGNORECASE) and tool_input.get("date") not in (None, ""):
        zone = next((str(tool_input.get(k)) for k in _ZONE_KEYS if tool_input.get(k)), "")
        yield "date", tool_input.get("date"), zone


def schedule_info(tool_name: str, tool_input: Dict[str, object], now: Optional[datetime] = None):
    """When the tool call says to send: (time, problem).

    time is aware UTC (naive when the call gave no zone: their local time), or None when it sends now or
    says nothing. problem is "" or the raw value that couldn't be read: a schedule the hook can't read
    is never taken as "now" (it could be 3 am).
    """
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    found = None
    for key, val, zone in _schedule_candidates(tool_name, tool_input):
        unit = _delay_unit(key)
        if unit is None or isinstance(val, dict):
            kind, dt = parse_send_time(val, zone, now=now)
        elif unit:
            kind, dt = parse_send_time(val, zone, now=now, delay_unit=unit)
        else:
            kind, dt = "bad", None  # a bare "delay" number: seconds or minutes? Can't tell.
        if kind == "bad":
            shown = json.dumps(val) if not isinstance(val, str) else val
            return None, "%s: %s" % (key, shown[:80])
        if kind == "at" and found is None:
            found = dt
    if found is None:
        return None, ""
    return (found if found.tzinfo is None else found.astimezone(timezone.utc)), ""


def schedule_time(tool_name: str, tool_input: Dict[str, object]) -> Optional[datetime]:
    """The time the tool call says to send at, as aware UTC. None when it sends now, says nothing, or the
    time can't be read (schedule_info says which). A time with no zone is returned naive: the compliance
    check reads it as the person's local time.
    """
    return schedule_info(tool_name, tool_input)[0]


CALL_CHANNELS = ("call", "voicemail")
AUDIENCE_CHANNELS = ("post", "linkedin", "ad")


def extract_send_fields(tool_name: str, tool_input: Dict[str, object]) -> Dict[str, object]:
    """Pull out what a send tool is about to send.

    Returns:
      channel      sms | email | whatsapp | call | voicemail | post | linkedin | ad | message
      segments     the pieces of text that each need a compliance pass, in order
                   (one for a normal message; a scheduled post thread can have more)
      extra        [{"field", "text"}]: other public words in the call (a post's title, a YouTube or Facebook
                   title, a Pinterest pin title, image alt text, a description) that aren't already inside
                   one of the segments. Each needs a pass of its own, like a segment.
      all_text     everything readable joined (every free-text field anywhere in the call, HTML as text),
                   for the private-details scan
      subject      email subject, if any
      recipients   list of {"raw", "kind": phone|email|id, "key"} (key is the
                   approval recipient key: last 10 digits or lowercased email;
                   ids have key "")
      audience     True for posts and ads that go to the public rather than a person
      unreadable   a short reason when the text can't be read at all
                   (for example sending a saved draft by id), else ""
      html_mismatch True when the email carries a plain body and an HTML body that say different
                   things (the HTML is what most people see, so it has to be the approved words too)
      attachments  True when the call carries attachments (their contents can't be read here)
    """
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    channel = channel_for(tool_name, tool_input)
    segments: List[str] = []
    subject = ""
    html_mismatch = False

    info = _info_obj(tool_input)
    if info:
        # Social scheduler shape: info.text, info.descendants[].text, info.firstCommentText
        main = info.get("text")
        if isinstance(main, str) and main.strip():
            segments.append(main)
        for d in info.get("descendants") or []:
            if isinstance(d, dict):
                t = d.get("text")
                if isinstance(t, str) and t.strip():
                    segments.append(t)
        fc = info.get("firstCommentText")
        if isinstance(fc, str) and fc.strip():
            segments.append(fc)
    elif isinstance(tool_input.get("comments"), list):
        # Comments that publish on their own later (Supergrow auto-plug comments): each one is a message.
        for c in tool_input.get("comments") or []:
            t = c.get("text") if isinstance(c, dict) else c
            if isinstance(t, str) and t.strip():
                segments.append(t)
    else:
        containers = [tool_input] + [tool_input.get(k) for k in NESTED_KEYS if isinstance(tool_input.get(k), dict)]
        for obj in containers:
            plain, html_val = _plain_and_html(obj)
            if not (plain or html_val):
                continue
            if plain and html_val and not same_words(plain, html_to_text(html_val)):
                html_mismatch = True
            segments.append(plain or html_to_text(html_val))
            break

    for key in SUBJECT_KEYS:
        val = _ci_get(tool_input, key)
        if isinstance(val, str) and val.strip():
            subject = val
            break

    if channel != "email" and subject:
        # A post's or a video's title goes out too. With no other words, the title is the message;
        # otherwise it's checked like any other public field below.
        if not segments:
            segments.append(subject)
        subject = ""

    recipients = extract_recipients(tool_input)
    audience = channel in AUDIENCE_CHANNELS and not recipients

    # Every other free-text field: titles, alt text, descriptions, nested anywhere (Metricool's info included).
    fields = free_text_fields(tool_input)
    covered = [_norm(t) for t in segments] + ([_norm(subject)] if subject else [])
    extra: List[Dict[str, str]] = []
    for path, text in fields:
        n = _norm(text)
        if _word_count(text) < 2 or any(n and n in c for c in covered):
            continue
        if any(n == _norm(e["text"]) for e in extra):
            continue
        extra.append({"field": path, "text": text})
    if not segments and extra:
        # No main text (an ad's copy, a video description in an odd field): those words are the message.
        segments.append(extra.pop(0)["text"])

    unreadable = ""
    if not segments:
        if channel in CALL_CHANNELS:
            segments.append("")  # a call carries no words; its pass (and the full check) is for the call itself
        elif any(isinstance(tool_input.get(k), str) and tool_input.get(k) for k in ("draftId", "draft_id")):
            unreadable = "it sends a saved draft by its id, and I can't read a saved draft from here"
        elif (info and info.get("media")) or any(tool_input.get(k) for k in (
                "video_url", "videoUrl", "photo_images", "image_url", "imageUrl", "media_url", "mediaUrl", "media")):
            unreadable = ""  # a media-only post (photo with no caption) has no text to check
        else:
            unreadable = "I couldn't find the message text in what the tool was given"

    seen = set()
    parts = []
    for t in [subject] + segments + [e["text"] for e in extra] + _all_strings(tool_input) + [t for _p, t in fields]:
        if t and t not in seen:
            seen.add(t)
            parts.append(t)
    all_text = "\n".join(parts).strip()
    return {
        "channel": channel,
        "segments": segments,
        "extra": extra,
        "all_text": all_text,
        "subject": subject,
        "recipients": recipients,
        "audience": audience,
        "unreadable": unreadable,
        "html_mismatch": html_mismatch,
        "attachments": has_attachments(tool_input),
    }


def has_attachments(tool_input: Dict[str, object]) -> bool:
    for key in ("attachments", "attachment", "files", "file_attachments", "attachmentIds", "attachment_ids"):
        val = _as_obj(_ci_get(tool_input, key))
        if val not in (None, "", [], {}, False):
            return True
    return False


def _iter_recipient_values(value) -> Iterable[str]:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield str(int(value))
    elif isinstance(value, str):
        # "a@x.com, b@y.com" or "Ana Lopez <ana@x.com>"
        found = _EMAIL_RE.findall(value)
        if found:
            for e in found:
                yield e
        else:
            for part in re.split(r"[;,]", value):
                if part.strip():
                    yield part.strip()
    elif isinstance(value, list):
        for item in value:
            for v in _iter_recipient_values(item):
                yield v
    elif isinstance(value, dict):
        for key in ("email", "address", "emailAddress", "phone", "number", "phoneNumber", "id", "contactId"):
            if key in value:
                for v in _iter_recipient_values(value.get(key)):
                    yield v


def extract_recipients(tool_input: Dict[str, object]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen = set()
    for key in RECIPIENT_KEYS:
        value = _ci_get(tool_input, key)
        if value is None:
            continue
        for raw in _iter_recipient_values(value):
            r = classify_recipient(raw, is_id_field=key in ID_KEYS)
            ident = (r["kind"], r["key"] or r["raw"])
            if ident in seen:
                continue
            seen.add(ident)
            out.append(r)
    return out


_SCHEME_RE = re.compile(r"^(?:whatsapp|tel|sms|smsto|mms|callto|phone):\s*", re.IGNORECASE)
_EXTENSION_RE = re.compile(r"\s*(?:ext\.?|extension|x|#)\s*\d{1,6}\s*$", re.IGNORECASE)


def phone_key(value) -> str:
    """The approval key for a phone: the last 10 digits, the same way the records read it (decision D9).
    "" when it isn't a phone number."""
    try:
        from insured_os import identity
        return identity.phone_key(value)
    except ImportError:  # same rules, without the records module
        bare = _EXTENSION_RE.sub("", _SCHEME_RE.sub("", str(value or "").strip())).strip()
        digits = re.sub(r"\D", "", bare)
        return digits[-10:] if len(digits) >= 10 else ""


def email_key(value) -> str:
    """The approval key for an email: the bare address, lowercased ("Ana <Ana@X.com>" -> "ana@x.com")."""
    try:
        from insured_os import identity
        return identity.email_key(value)
    except ImportError:
        m = _EMAIL_RE.search(str(value or ""))
        return m.group(0).strip(".").lower() if m else ""


def classify_recipient(raw: str, is_id_field: bool = False) -> Dict[str, str]:
    raw = str(raw).strip()
    if "@" in raw and not _SCHEME_RE.match(raw):
        email = email_key(raw)
        return {"raw": raw, "kind": "email", "key": email or raw.lower()}
    # Twilio style addresses ("whatsapp:+1305...", "tel:+1...") and a trailing extension are still a phone.
    # identity.phone_key is the one cleaner the records, the engine and the hooks all use (D9).
    try:
        from insured_os import identity
        bare = identity.clean_phone_text(raw)
    except ImportError:
        bare = _EXTENSION_RE.sub("", _SCHEME_RE.sub("", raw)).strip()
    if not is_id_field and re.fullmatch(r"[\d\s()+.\-]+", bare) and 10 <= len(re.sub(r"\D", "", bare)) <= 15:
        key = phone_key(raw)
        if key:
            return {"raw": raw, "kind": "phone", "key": key}
    return {"raw": raw, "kind": "id", "key": ""}


def recipient_key_for_person(person: Optional[Dict[str, object]], channel: str) -> str:
    """Approval key for a person found by CRM id: their email for email, their phone for texts,
    WhatsApp and calls. Matches what ios_check.py --approve records (approvals.key_for_item)."""
    if not person:
        return ""
    email = email_key(person.get("email"))
    phone = phone_key(person.get("phone"))
    if channel == "email":
        return email
    if channel in ("sms", "whatsapp", "call", "voicemail"):
        return phone
    return phone or email


# ---------------------------------------------------------------- browser and computer tools

# Words that mean a step only a licensed agent (or the client) may take.
_BLOCK_PATTERNS = [
    r"e[\s-]?sign(ature|ed|ing)?",
    r"esign(ature|ed|ing)?",
    r"sign(ature|ing)?",
    r"submit",
    r"bind",
    r"authori[sz]e",
    r"pay",
    r"pay\s+now",
    r"make\s+(a\s+)?payment",
    r"confirm\s+payment",
    r"purchase",
    r"place\s+(the\s+|my\s+)?order",
    r"finali[sz]e(\s+(the\s+)?application)?",
    r"complete\s+(the\s+|my\s+)?app(lication)?",
    r"lock\s+(the\s+|my\s+)?app(lication)?",
    r"send\s+(the\s+|my\s+)?app(lication)?",
    r"confirm\s+(and|&)\s+send",
    r"transmit",
    r"send\s+to\s+(the\s+)?carrier",
    r"lock\s+(and|&)\s+sign",
    r"send\s+to\s+(the\s+)?underwriting",
    r"(?:submit|send)\s+(?:it\s+)?(?:for|to)\s+(?:the\s+)?underwriting",
    r"issue\s+(the\s+|this\s+)?polic(y|ies)",
    r"checkout",
    r"enviar\s+(la\s+|mi\s+)?solicitud",
    r"enviar\s+(la\s+|mi\s+)?aplicaci[oó]n",
    r"firmar",
    r"firma\s+electr[oó]nica",
    r"pagar(\s+ahora)?",
    r"realizar\s+(el\s+)?pago",
    r"finalizar(\s+(la\s+)?solicitud)?",
    r"confirmar\s+(el\s+)?pago",
]
BLOCK_RE = re.compile(r"\b(?:" + "|".join(_BLOCK_PATTERNS) + r")\b", re.IGNORECASE)

# Words that are final-step buttons inside a carrier e-app but everyday clicks elsewhere (cookie
# banners say "I agree"). They block only while an e-app session is open.
_SESSION_BLOCK_PATTERNS = [
    r"approve",
    r"accept\s+(and|&)(\s+\w+)?",
    r"i\s+agree",
    r"i\s+accept",
    r"lock",
    r"attest",
    r"certify",
    r"acepto",
    r"estoy\s+de\s+acuerdo",
    r"aceptar\s+y\s+continuar",
    r"certifico",
    r"agree\s+(and|&)\s+continue",
    r"confirm\s+(and|&)\s+continue",
    r"acknowledge",
]
SESSION_BLOCK_RE = re.compile(r"\b(?:" + "|".join(_SESSION_BLOCK_PATTERNS) + r")\b", re.IGNORECASE)

# Short button labels that are a final step inside an e-app ("Complete", "Accept", "Enroll now", "Apply Now",
# "Check out"). They only count when they are the whole label (with "button", "the" or "clicks" around
# them), so "Click Next to complete section 2" stays an ordinary click.
_FINAL_LABEL_RE = re.compile(
    r"^(?:(?:left\s+)?clicks?(?:\s+on)?|press(?:es)?|taps?|selects?|hits?|choose|chooses)?\s*(?:the\s+)?"
    r"(?:complete|accept|enroll(?:ment)?(?:\s+now)?|apply(?:\s+now)?|check\s+out|finish(?:\s+and\s+send)?)"
    r"(?:\s+(?:button|btn|link))?$", re.IGNORECASE)
SEND_LABEL_RE = re.compile(
    r"(?:(?:left\s+)?clicks?(?:\s+on)?\s+)?(?:the\s+)?"
    r"(?:send(?:\s+(?:now|email|message|text))?|reply(?:\s+all)?|post|publish|enviar)"
    r"(?:\s+(?:button|btn|link))?", re.IGNORECASE)


def final_step_label(text: str) -> Optional[str]:
    """The label when a string is just a final-step button name (session-only words). None otherwise."""
    t = normalize_label(text).strip().rstrip(".!")
    m = _FINAL_LABEL_RE.match(t)
    return t if m else None

# Run-together labels: "SUBMITAPP", "submitapplication", "ESIGNNOW", "BINDPOLICY".
_JOINED_RE = re.compile(
    r"^(?:e?sign(?:ature)?|submit|bind|finali[sz]e)(?:app|apps|application|now|form|btn|button|policy|case|all|here|and\w*)$",
    re.IGNORECASE)
_CAPS_PREFIX_RE = re.compile(r"^(?:SUBMIT|ESIGN|BIND|FINALI[SZ]E|SIGN(?!IN|ON|UP|OUT|OFF))[A-Z]*$")

# Phrases that contain a blocked word but are fine (signing in to a portal).
_ALLOW_PATTERNS = [
    r"sign(ed|ing)?\s*[-_]?\s*(in|on|up|out|off)\b",
    r"log\s*[-_]?\s*(in|on|out)\b",
    r"signature\s+on\s+file",
    r"iniciar\s+sesi[oó]n",
]
ALLOW_RE = re.compile(r"(?:" + "|".join(_ALLOW_PATTERNS) + r")", re.IGNORECASE)

# Keys whose values are never labels or typed text.
_SKIP_KEYS = {"url", "app", "tabId", "tab_id", "window_id", "windowId", "coordinate", "start_coordinate",
              "region", "scale", "duration", "repeat", "scroll_amount", "scroll_direction", "modifiers",
              "save_to_disk", "element_index", "ref", "button", "count"}

READ_ONLY_ACTIONS = {"screenshot", "zoom", "scroll", "scroll_to", "wait", "hover", "mouse_move",
                     "cursor_position", "get_page_text", "read_page", "find", "navigate"}

SUBMIT_KEYS = {"enter", "return", "kp_enter", "space", "spacebar"}


def normalize_label(text: str) -> str:
    """Make selectors and camelCase readable: "#btnSubmitApp" -> "btn submit app"."""
    t = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text))
    t = re.sub(r"[_#.\[\]=:'\"/>(){}*,;|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def find_blocked_words(text: str, session: bool = False) -> Optional[str]:
    """The first sign / submit / pay style word in text, ignoring "sign in" and friends. None if clean.

    session=True also counts the words that are only a final step inside an e-app (approve,
    I agree, accept and continue, lock).
    """
    if not text:
        return None
    norm = normalize_label(text)
    cleaned = ALLOW_RE.sub(" ", norm)
    m = BLOCK_RE.search(cleaned)
    if m:
        return m.group(0)
    for token in re.findall(r"[A-Za-z]+", cleaned):
        if len(token) >= 6 and (_JOINED_RE.match(token) or _CAPS_PREFIX_RE.match(token)):
            return token
    if session:
        m = SESSION_BLOCK_RE.search(cleaned)
        if m:
            return m.group(0)
    return None


def find_final_label(strings: Iterable[str]) -> Optional[str]:
    """Inside an e-app: the first string that is only a final-step button label ("Complete", "Enroll now")."""
    for s in strings:
        hit = final_step_label(s)
        if hit:
            return hit
        # An action summary names the button in quotes or after "the": "Clicks the Accept button".
        m = re.search(r"\bthe\s+['\"]?([A-Za-z ]{3,30}?)['\"]?\s+(?:button|btn|link)\b", str(s), re.IGNORECASE)
        if m and final_step_label(m.group(1)):
            return m.group(1)
    return None


def url_words(url: str) -> str:
    """The readable words in a URL's path and query (the host is left out)."""
    from urllib.parse import unquote, urlsplit
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return str(url or "")
    return unquote(" ".join([parts.path, parts.query, parts.fragment])).replace("/", " ").replace("&", " ")


def is_script_url(url: str) -> bool:
    return str(url or "").strip().lower().replace("\t", "").replace("\n", "").startswith(("javascript:", "vbscript:"))


def collect_strings(obj, skip_keys=_SKIP_KEYS) -> List[str]:
    """Every string value in a tool input, except keys that are never labels (url, coordinates, ids)."""
    out: List[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in skip_keys:
                continue
            out.extend(collect_strings(v, skip_keys))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(collect_strings(v, skip_keys))
    return out


def split_actions(tool_name: str, tool_input: Dict[str, object]) -> List[Dict[str, object]]:
    """One entry per real action: {"name", "action", "input"}. Batches are opened up."""
    seg = tool_segment(tool_name)
    actions = tool_input.get("actions")
    if isinstance(actions, list) and ("batch" in seg.lower() or actions):
        out = []
        for item in actions:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("input"), dict):
                sub = item["input"]
                out.append({"name": str(item.get("name") or ""), "action": str(sub.get("action") or ""),
                            "input": sub})
            else:
                out.append({"name": seg, "action": str(item.get("action") or ""), "input": item})
        return out
    return [{"name": seg, "action": str(tool_input.get("action") or ""), "input": tool_input}]


def classify_action(name: str, action: str, inp: Dict[str, object]) -> str:
    """read | click | key | type | script | fill | other"""
    n = (name or "").lower()
    a = (action or "").lower()
    if a in READ_ONLY_ACTIONS or n in READ_ONLY_ACTIONS:
        return "read"
    if n in ("javascript_tool", "javascript_exec") or "evaluate" in n or "run_code" in n or a == "javascript_exec":
        return "script"
    if "click" in a or "click" in n or "mouse_down" in a or "mouse_up" in a or "mouse_down" in n:
        return "click"
    if a in ("key", "hold_key") or n.endswith("key") or "press" in n:
        return "key"
    if a == "type" or n.endswith("type") or n.endswith("_type"):
        return "type"
    if "form_input" in n or "fill" in n or "select" in n or "upload" in n:
        return "fill"
    if "menu" in n or "dialog" in n or "drag" in n or "drag" in a:
        return "click"
    return "other"


def key_submits(inp: Dict[str, object]) -> bool:
    text = " ".join(str(inp.get(k) or "") for k in ("text", "key", "keys"))
    tokens = re.split(r"[\s+]+", text.lower())
    return any(t in SUBMIT_KEYS for t in tokens)


def element_label(inp: Dict[str, object]) -> str:
    """Words that come from the page (Playwright "element", a selector, a menu path). Not the model's own summary."""
    parts = []
    for k in ("element", "selector", "label", "name", "title", "menu", "menu_path", "item", "button_text", "query"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v)
        elif isinstance(v, list):
            parts.extend(str(x) for x in v if isinstance(x, str))
    return " ".join(parts)
