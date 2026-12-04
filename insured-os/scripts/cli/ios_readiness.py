"""Read host capability evidence and diagnose one workflow without changing its records."""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from insured_os import context, readiness  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("show", "diagnose", "record"))
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--host", choices=readiness.HOSTS, default="plain-chat")
    parser.add_argument("--plan", default="unknown")
    parser.add_argument("--tool", default="none")
    parser.add_argument("--tool-visible", action="store_true")
    parser.add_argument("--workflow", choices=readiness.WORKFLOWS)
    parser.add_argument("--missing-data", action="store_true")
    parser.add_argument("--habit-gap", action="store_true")
    parser.add_argument("--permitted", action="store_true")
    parser.add_argument("--confirmed", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = context.require_folder(args.data_dir)
        if args.command == "record":
            if not args.confirmed:
                raise ValueError("Confirm the observation before recording it.")
            result = readiness.record(root, json.load(sys.stdin))
        else:
            result = readiness.matrix(root, args.host, args.plan, args.tool, args.tool_visible)
            if args.command == "diagnose":
                if not args.workflow:
                    raise ValueError("Choose one existing workflow to check.")
                result = readiness.diagnose(root, args.workflow, result, args.missing_data, args.habit_gap,
                                            args.permitted)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}))
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
