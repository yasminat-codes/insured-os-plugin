"""Run the Insured OS system check.

    python3 insured-os/scripts/cli/ios_doctor.py            friendly report
    python3 insured-os/scripts/cli/ios_doctor.py --json     machine JSON for Claude
    python3 insured-os/scripts/cli/ios_doctor.py --data-folder PATH   (or --data-dir PATH)
    python3 insured-os/scripts/cli/ios_doctor.py --surface cowork|claude-code|chat
    python3 insured-os/scripts/cli/ios_doctor.py --version  one line: Python version and system

Works from any folder. It never installs anything; it tells Claude the exact
command to run for this computer.

This file avoids newer Python syntax on purpose, so an old Python can still
open it and say plainly that it's too old.
"""
import json
import os
import platform
import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

MIN = (3, 9)


def _too_old(as_json):
    ver = ".".join(str(x) for x in sys.version_info[:3])
    msg = ("Python " + ver + " is too old. Insured OS needs Python 3.9 or newer "
           "for its safety checks.")
    fix = "Say 'run a system check' and Claude will install a newer Python for you."
    if as_json:
        system = platform.system()
        name = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(system, "other")
        print(json.dumps({
            "os": name,
            "python": ver,
            "checks": [{"id": "python", "ok": False, "message": msg, "fix": fix,
                        "command": "", "required": True}],
            "ready": False,
        }, indent=2))
    else:
        print("Insured OS system check")
        print("NEED  " + msg)
        print("      What to do: " + fix)
    return 0


def main():
    as_json = "--json" in sys.argv[1:]
    if "--version" in sys.argv[1:]:
        print("Python " + ".".join(str(x) for x in sys.version_info[:3]) + " on " + platform.system())
        return 0 if tuple(sys.version_info[:2]) >= MIN else 1
    if tuple(sys.version_info[:2]) < MIN:
        return _too_old(as_json)
    here = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.dirname(here)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from insured_os import doctor
    return doctor.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
