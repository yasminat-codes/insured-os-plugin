"""Show, explain or change the agent's check levels."""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths  # noqa: E402
from insured_os.compliance import levels  # noqa: E402


PRESETS = {"careful": "block", "balanced": "warn", "hands-off": "off"}
ALWAYS_ON = (
    "When someone asks you to stop, Insured OS won't send anything their stop covers.",
    "Insured OS never signs or submits an application.",
    "You see and approve the exact words before anything goes out. You can approve a reminder template once.",
)
STOP_REFUSAL = ("That one stays on for everyone. When someone asks you to stop, Insured OS won't send to them. "
                "It protects you from fines.")
LEVEL_HELP = (
    "Block - use the strict check. It can hold the message or propose a fix for you to approve.",
    "Warn - flag the issue and suggest a fix when possible. You decide whether to use it.",
    "Off - keep checking for the issue and leave it out of the reply.",
)
WHY = {
    "promises": "State insurance advertising rules restrict misleading claims about a policy or its benefits.",
    "income": "Earnings claims can mislead recruits. State licensing rules also limit sales work and sales-based pay.",
    "tax_legal": "Tax and legal advice can depend on facts and rules outside an insurance agent's role.",
    "private_details": "State privacy rules and carrier policies can limit how personal information is shared.",
    "gifts": "State insurance rules can limit gifts and rebates tied to a policy sale.",
    "replacement": "State rules and carriers can require a notice and records when new coverage replaces a policy.",
    "consent": "Federal and state rules can require permission before certain calls and texts.",
    "hours": "Federal and state rules can limit the hours and number of sales calls or texts.",
    "licensing": "State rules govern who may sell insurance and which license details an agent must show.",
    "channels": "Texting providers and messaging platforms set their own rules. Federal law covers commercial email.",
    "ads": "Insurance advertising rules apply on social media too. Some carriers require approval before an ad runs.",
    "applications": "State annuity rules can require training and a record of why a recommendation fits the customer.",
}


def _refuse(message):
    print(message, file=sys.stderr)
    return 2


def _name_or_error(group_id):
    code = group_id.upper().replace("-", "_").replace(" ", "_")
    if code in ("OPT_OUT", "STOP", "STOPS", "OPT_OUT_CHECKING") or code in levels.FLOOR_CODES - {
            "AGENT_ONLY_ACTION", "NOT_APPROVED"}:
        return "", STOP_REFUSAL
    if code in ("AGENT_ONLY_ACTION", "SIGN", "SUBMIT", "APPLICATION_SIGNING"):
        return "", "That one stays on for everyone. Insured OS never signs or submits an application."
    if code in ("NOT_APPROVED", "APPROVAL", "SEND_APPROVAL"):
        return "", "That one stays on for everyone. You approve the exact words before they go out."
    if group_id in levels.GROUPS:
        return levels.GROUPS[group_id]["name"], ""
    return "", f"I don't know that rule group. Choose from {', '.join(levels.GROUPS)}."


def _show(loaded, as_json):
    groups = levels.describe(loaded)
    if as_json:
        print(json.dumps({"default": loaded["default"], "groups": groups, "always_on": ALWAYS_ON,
                          "source": loaded["source"]}, ensure_ascii=False))
    else:
        print(f"Default level is {loaded['default']}. {loaded['source']}")
        for group in groups:
            print(f"{group['name']} ({group['id']}) - {group['level']}. {group['what']}")
        for rule in ALWAYS_ON:
            print(f"Always on - {rule}")


def _confirmation(name, level):
    if level == "block":
        return f"Okay. From now on I'll hold anything with {name} until it's changed."
    action = "warn you about" if level == "warn" else "stop mentioning"
    return (f"Okay. From now on I'll {action} {name}. You decide what goes out, and you're responsible for it. "
            "I'm not a lawyer and this isn't legal advice.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("show", "preset", "set", "explain"))
    parser.add_argument("target", nargs="?")
    parser.add_argument("level", nargs="?")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--confirmed", action="store_true", help="save after the agent says yes")
    parser.add_argument("--json", action="store_true", help="show as JSON")
    args = parser.parse_args(argv)

    name = ""
    if args.command in ("set", "explain"):
        name, error = _name_or_error(args.target or "")
        if error:
            return _refuse(error)
        if args.command == "explain":
            if args.level:
                return _refuse("Give one rule group to explain.")
            print("\n".join((name, levels.GROUPS[args.target]["what"], WHY[args.target], *LEVEL_HELP)))
            return 0
        if args.level not in levels.LEVELS:
            return _refuse("Choose block, warn or off.")
    elif args.command == "preset" and (args.target not in PRESETS or args.level):
        return _refuse("Choose careful, balanced or hands-off.")
    elif args.command == "show" and args.target:
        return _refuse("Use show on its own to see all rule groups.")

    data_dir = Path(args.data_dir).expanduser() if args.data_dir else paths.find_data_folder()
    if data_dir is None or not data_dir.is_dir() or paths.is_inside_plugin(data_dir):
        return _refuse("I can't find your data folder. Pass its path with --data-dir or run setup first.")
    if args.command == "show":
        _show(levels.load(data_dir), args.json)
        return 0

    preset = args.command == "preset"
    new = PRESETS[args.target] if preset else args.level
    if preset:
        preview = f"I would set all groups to {new} and clear any individual group choices."
    else:
        preview = f"I would set {name} to {new}."
    if not args.confirmed:
        print(preview + " Nothing has changed.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = data_dir / "logs" / "rule-changes.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with paths.file_lock(data_dir / "settings.json"):
            loaded = levels.load(data_dir)
            group_id = "all" if preset else args.target
            old = loaded["default"] if preset else loaded["groups"].get(group_id, loaded["default"])
            default = new if preset else loaded["default"]
            groups = {} if preset else dict(loaded["groups"], **{group_id: new})
            with path.open("a", encoding="utf-8") as log:
                levels.save(data_dir, default=default, groups=groups, now=stamp)
                log.write(json.dumps({"time": stamp, "group": group_id, "old_level": old, "new_level": new}) + "\n")
    except OSError:
        return _refuse("I couldn't save and log the change. Check the folder permissions and show your rules again.")
    subject = "findings from your adjustable checks" if preset else name[0].lower() + name[1:]
    print(_confirmation(subject, new))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
