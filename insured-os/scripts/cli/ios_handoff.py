"""Prepare and review a minimal handoff locally. This tool does not send or share access."""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from insured_os import context, handoffs  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "review", "export"))
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--confirmed", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = context.require_folder(args.data_dir)
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict) or "confirmed" in payload:
            raise ValueError("Use a JSON object with the handoff details.")
        command = {"prepare": handoffs.prepare, "review": handoffs.review, "export": handoffs.export}[args.command]
        result = command(root, **payload, confirmed=args.confirmed)
    except (OSError, ValueError, TypeError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "Check the handoff details and whether the record is on file."
        print(json.dumps({"ok": False, "message": message}))
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
