"""Load a skill's lessons, local rules, setup state and daily calibration.

Also says, every time:
  account_gate        "required": check the Insured OS account with the account connector
                      (get_account_status) before the first Insured OS task, saying nothing while it's
                      active (D-A).
  detected_time_zone  this computer's IANA time zone (America/New_York) when it can tell, for setup to offer
                      for a yes (F14); "" in Claude's desktop app workspace.
  data_dir_note       when there's no folder, why, in plain words.
"""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

from insured_os import doctor, pass_gate, paths, records, settings
from ios_settings import _find_folder


def _run(script, state, arg, env):
    try:
        result = subprocess.run([sys.executable, str(script), "--state-dir", str(state), arg],
                                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=240)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"The skill check couldn't run ({type(exc).__name__})."
    return result.returncode == 0, (result.stdout if not result.returncode else result.stderr or result.stdout).strip()


# Owner testing only; see the build notes for December 3, 2026, section 5.
DEV_BYPASS_ENV = "INSURED_OS_DEV_ACCOUNT_BYPASS"


def account_gate() -> str:
    return "dev-bypass" if os.environ.get(DEV_BYPASS_ENV, "").strip() == "1" else "required"


def folder_note(given) -> str:
    """Why there's no folder, in plain words (no commands or settings names)."""
    if given:
        return ("That folder isn't an Insured OS folder, so I'm working without one for now. Tell me where your "
                "Insured OS folder is, or say 'set up Insured OS' to make one.")
    info = paths.explain_data_folder()
    source = info.get("source")
    if source in paths.MANY_SOURCES:
        return ("I found more than one Insured OS folder and won't guess which one holds your opt-outs. Tell me "
                "which one you use.")
    if source in (paths.SOURCE_SETTINGS_DAMAGED, paths.SOURCE_POINTER_BROKEN):
        return ("Your Insured OS folder needs a quick fix before I can use it. Say 'run a system check' and I'll "
                "sort it out. Your clients and logs are fine.")
    return "There's no Insured OS folder yet. Say 'set up Insured OS' and setup makes one in a minute or two."


def load_start(skill, root, today):
    system = platform.system()
    # Bash and files opened with Read never see ${CLAUDE_PLUGIN_ROOT}: give the real folder for copied commands.
    out = {"plugin_root": str(SCRIPTS.parent), "data_dir": str(root) if root else None, "platform": system,
           "mac_tools_ok": not doctor.apple_tools_missing() if system == "Darwin" else None,
           "lessons": "", "local_rules": "", "calibration": None, "settings": {},
           "account_gate": account_gate(), "detected_time_zone": paths.detected_time_zone()}
    if root is None:
        return out
    current = settings.load(root)
    profile = records.read_agent_profile(root)
    resume = settings.resume_summary(current)
    out["settings"] = {key: resume.get(key) for key in ("next_step", "done", "later", "lane")}
    out["settings"].update({key: profile.get(key) for key in ("ai_mode", "answer_length")})
    state = root / "skill-state" / skill.name
    tmp = state / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TMPDIR=str(tmp), TEMP=str(tmp), TMP=str(tmp), PYTHONDONTWRITEBYTECODE="1")
    ok, lessons = _run(skill / "scripts" / "learn.py", state, "show", env)
    if ok:
        out["lessons"] = lessons
    else:
        out["lessons_note"] = lessons
    try:
        out["local_rules"] = (state / "SKILL.local.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        pass
    if pass_gate.is_shell():
        # The public shell holds no calibration files; the account server owns that part.
        out["calibration"] = "not_in_shell"
        return out
    stamp = state / ".warmed"
    with paths.file_lock(stamp):
        try:
            warmed = stamp.read_text(encoding="utf-8").strip() == f"{today} pass"
        except (OSError, UnicodeError):
            warmed = False
        if warmed:
            out["calibration"] = "skipped_today"
        else:
            ok, detail = _run(skill / "scripts" / "calibrate.py", state, "--auto", env)
            out["calibration"] = "pass" if ok else "failed"
            if not ok:
                out["calibration_details"] = detail
            paths.write_text_safely(stamp, f"{today} {out['calibration']}\n")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill", required=True)
    parser.add_argument("--data-dir")
    parser.add_argument("--now", help="ISO date or time, for tests")
    parser.add_argument("--pass", dest="pass_token", help="the signed pass the account server gave with the skill")
    args = parser.parse_args(argv)
    parent = SCRIPTS.parent / "skills"
    if not re.fullmatch(r"[a-z0-9-]+", args.skill) or not (parent / args.skill / "SKILL.md").is_file():
        parser.error("I couldn't find that Insured OS skill.")
    try:
        today = datetime.fromisoformat(args.now.replace("Z", "+00:00")).date() if args.now else date.today()
    except ValueError:
        parser.error("Give the date in YYYY-MM-DD form.")
    root, issue = _find_folder(args.data_dir)
    out = load_start(parent / args.skill, root, today.isoformat())
    if args.pass_token is not None:
        ok, payload, why = pass_gate.verify_pass(args.pass_token, skill=args.skill)
        if not ok:
            out["pass"] = {"status": "refused", "why": why}
        elif root is None or pass_gate.store_pass(root, args.skill, args.pass_token) is None:
            out["pass"] = {"status": "not_stored", "why": "There's no Insured OS folder to keep it in yet."}
        else:
            out["pass"] = {"status": "stored", "expires": payload["exp"]}
    if issue or root is None:
        out["data_dir_note"] = folder_note(args.data_dir)
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
