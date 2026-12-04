"""SessionStart hook: put the agent's start-here context in front of Claude every session (D48).

At the start of every Claude session (Cowork and Claude Code: startup, resume, clear and compact),
this prints the agent's start-here summary from their data folder, so who they are, their business,
their tone of voice and which file to read for what are always there without them doing anything.

What it prints, as plain text (Claude Code adds plain stdout from a SessionStart hook to the context):
  - one first line: HEADER below
  - the start-here text from insured_os.context.summary_text(data_dir, max_chars=...)
  - ACCOUNT_LINE: check the Insured OS account quietly before the first Insured OS task (D-A)
  - when setup isn't finished, one last line with the setup progress bar (the front door decides
    whether to offer to finish it), as "Setup progress: <line>". Left out when the agent turned setup
    reminders off
    (settings setup_nudges "off")
The whole output stays under 9,000 characters (MAX_TOTAL).

It's informational, never a gate:
  - no data folder, two or more folders, a damaged pointer, or a folder that isn't an Insured OS
    folder: it prints nothing
  - any error: it prints nothing and exits 0. A broken progress line only drops that line.
  - it always exits 0, never writes a file, and reads no client data (context.py reads only agent/,
    the compliance profile's frontmatter and settings.json, and never prints an NPN, license number,
    address or phone)
  - it doesn't read stdin, so it can't wait on it

Run through the launcher: sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/hooks/session_context.py
The launcher treats session_* scripts as informational: with no usable Python it prints nothing and
exits 0, and once this script has run it always exits 0 and shows no stderr.
"""

import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

HEADER = ("Insured OS: the agent's context, from their data folder. "
          "Read the files it names before tasks that need them.")
ACCOUNT_LINE = ("Before the first Insured OS task, run ios_start.py, then check the Insured OS account quietly with "
                "get_account_status (skip it silently when ios_start's account_gate isn't required). "
                "Say nothing about it when it's active.")
MAX_TOTAL = 9000  # D48 hard cap: the whole output stays under this many characters


def _progress_line(data_dir) -> str:
    """The setup progress bar line when setup isn't finished and reminders are on, else "".

    Any problem gives "".
    """
    try:
        from insured_os import settings as settings_mod
        current = settings_mod.load(data_dir)
        if not settings_mod.nudges_on(current):  # the agent said stop reminding me
            return ""
        if settings_mod.setup_complete(current):
            return ""
        line = str(settings_mod.progress(current).get("line") or "").strip()
        line = line.replace("\r", " ").replace("\n", " ")
        return ("Setup progress: " + line) if line else ""
    except Exception:  # noqa: BLE001  the progress line is a nice-to-have
        return ""


def build_output() -> str:
    """The text to print, or "" when there's nothing to say. May raise; main() catches everything."""
    scripts_dir = Path(__file__).resolve().parent.parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from insured_os import paths, context

    data_dir = paths.find_data_folder()  # None when not found, more than one, or a damaged pointer
    if data_dir is None:
        return ""

    progress = _progress_line(data_dir)
    # Room for the summary: the cap, less the header, the progress line and their line breaks,
    # with a little margin so the total stays strictly under MAX_TOTAL.
    room = MAX_TOTAL - len(HEADER) - 1 - len(ACCOUNT_LINE) - 1 - (len(progress) + 1 if progress else 0) - 10
    if room <= 0:
        return ""
    summary = str(context.summary_text(data_dir, max_chars=room) or "").strip()
    if not summary:
        return ""  # not an Insured OS folder, or nothing in it yet
    if len(summary) > room:
        summary = summary[:room].rstrip()

    lines = [HEADER, summary, ACCOUNT_LINE]
    if progress:
        lines.append(progress)
    out = "\n".join(lines) + "\n"
    if len(out) >= MAX_TOTAL:  # belt and braces: never over the cap
        out = out[:MAX_TOTAL - 1]
    return out


def main() -> int:
    try:
        out = build_output()
    except BaseException:  # noqa: BLE001  informational hook: any error means print nothing
        return 0
    if out:
        try:
            sys.stdout.write(out)
            sys.stdout.flush()
        except Exception:  # noqa: BLE001  a closed pipe or an encoding problem: nothing more to do
            pass
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException:  # noqa: BLE001
        code = 0
    sys.exit(code)
