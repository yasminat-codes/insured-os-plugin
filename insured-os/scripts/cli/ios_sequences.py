"""The days a follow-up sequence falls on (follow-up skill). A short form of `ios_followup.py dates`.

    scripts/run scripts/cli/ios_sequences.py no-show --start 2026-11-16
    scripts/run scripts/cli/ios_sequences.py quote --start 2026-11-11 --data-dir "<folder>"

Prints the dates on one line, separated by a comma and a space, then nothing else. With --data-dir, the agent's own timings in
skill-state/follow-up/sequences.json are used when they set them. Exit 2 for a kind or date it can't read.
"""

import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True

_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import sequences  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="The days a follow-up sequence falls on.")
    ap.add_argument("kind", help="new-lead, no-show, quote or nurture")
    ap.add_argument("--start", required=True, help="the day of the real event (2026-11-16)")
    ap.add_argument("--data-dir", help="use the agent's own timings from this data folder")
    args = ap.parse_args(argv)
    try:
        days = sequences.sequence_dates(args.kind, args.start,
                                        data_dir=Path(args.data_dir) if args.data_dir else None)
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    sys.stdout.write(", ".join(d.isoformat() for d in days) + "\n")
    return 0


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_sequences")
    raise SystemExit(main())
