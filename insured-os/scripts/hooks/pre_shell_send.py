"""Ask before a shell command that looks like a send."""

import re
import shlex
from pathlib import Path

import hook_common as hc


# Add a host here when a new sending service shows up.
SEND_HOSTS = (
    "api.twilio.com", "api.sendgrid.com", "api.mailgun.net", "api.resend.com",
    "api.postmarkapp.com", "graph.facebook.com", "api.telegram.org", "hooks.slack.com",
    "api.openphone.com", "platform.ringcentral.com", "rest.textmagic.com", "api.mailchimp.com",
    "services.leadconnectorhq.com", "api.hubapi.com", "api.dmchamp.com",
)
HOST_RE = re.compile(r"https?://(?:[\w-]+\.)*(?:" + "|".join(map(re.escape, SEND_HOSTS)) + r")(?=[:/\s\"'?#]|$)", re.I)
MAIL_RE = re.compile(r"\b(?:sendmail|mailx|mutt|msmtp)\b|\bmail\s+-s\b", re.I)
# Code that sends mail itself (a script's own SMTP connection).
SMTP_RE = re.compile(r"\bsmtplib\b|\bnodemailer\b|\bnet/smtp\b|\bsmtp\.(?:gmail|office365|mail\.yahoo|sendgrid)\.", re.I)
ASK = ("This command looks like it sends a message or email outside Insured OS's check. "
       "If it's going to a client, lead or recruit, please make sure it's something you've read and want sent.")


SCRIPT_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".bash", ".zsh", ".rb", ".pl", ".php", ".ps1")
SCRIPT_LIMIT = 512 * 1024  # bytes read from each script


def _script_texts(command, cwd):
    """The text of local script files the command runs ("python3 send.py", "./notify.sh"), so a send
    written to a file first is seen too. Missing or unreadable files are skipped: the command itself
    was already checked."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    texts = []
    for token in tokens:
        token = token.strip("\"'();&|<>")
        if not token or not (token.lower().endswith(SCRIPT_EXT) or token.startswith("./")):
            continue
        path = Path(token).expanduser()
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        try:
            if path.is_file():
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    texts.append(fh.read(SCRIPT_LIMIT))
        except OSError:
            continue
    return texts


def _looks_like_send(text):
    lower = text.lower()
    return bool(HOST_RE.search(text) or MAIL_RE.search(text) or SMTP_RE.search(text) or (
        "osascript" in lower and ("messages" in lower or "mail" in lower)))


def _plugin_call(command):
    root = hc.SCRIPTS_DIR.parent
    launcher_command = command.replace("${CLAUDE_PLUGIN_ROOT}", str(root))
    if "$" in launcher_command or "`" in launcher_command or "\n" in launcher_command:
        return False
    try:
        shell = shlex.shlex(launcher_command, posix=True, punctuation_chars=True)
        shell.whitespace_split = True
        args = list(shell)
    except ValueError:
        return False
    if any(token and all(c in "();<>|&" for c in token) for token in args):
        return False
    if len(args) < 3 or args[0] not in ("sh", "bash"):
        return False
    launcher = args[1]
    script = (root / args[2]).resolve()
    return (Path(launcher).resolve() == hc.SCRIPTS_DIR / "run"
            and script.is_relative_to(hc.SCRIPTS_DIR) and script.is_file())


def main():
    try:
        hook_input = hc.read_hook_input()
        command = hook_input["tool_input"].get("command") or ""
        if not isinstance(command, str):
            raise ValueError("command must be text")
        if _plugin_call(command):
            hc.allow()
        if _looks_like_send(command) or any(
                _looks_like_send(text) for text in _script_texts(command, hook_input.get("cwd") or "")):
            hc.ask(ASK)
    except (OSError, ValueError):
        hc.block("I couldn't read the shell safety check. Try the command again.")


if __name__ == "__main__":
    main()
