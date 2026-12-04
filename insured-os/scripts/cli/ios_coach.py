"""The sales coach's tool (sales-coach skill): practice sessions, the score, the call-review consent
gate, the first-cases pathway, the weekly plan and the objection library.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_coach.py score --marks opener=2,discovery=1.5,objections=1 [--pressure-used]
    scripts/run scripts/cli/ios_coach.py review-check --transcript "<file>" [--consent yes|no|unsure]
    scripts/run scripts/cli/ios_coach.py log --focus discovery --persona skeptical-parent --score 6 \
        --behavior "..." --next-exercise "..." [--kind roleplay|call_review] [--source synthetic|own_scrubbed|own_call_consented]
    scripts/run scripts/cli/ios_coach.py sessions [--focus close]
    scripts/run scripts/cli/ios_coach.py pathway start|show [--learner licensed|unlicensed]
    scripts/run scripts/cli/ios_coach.py pathway done --step 2-discovery --session PS-20261116-ab12cd34 [--applied]
    scripts/run scripts/cli/ios_coach.py plan [--focus "my close"] [--second objections] [--sessions 3] [--prepared-by claude]
    scripts/run scripts/cli/ios_coach.py plan-status --status accepted|revised|rejected [--week 2026-11-16] [--reason "..."]
    scripts/run scripts/cli/ios_coach.py objection add --objection "..." --answer "..." [--source roleplay|own_call --consent yes] [--worked yes]
    scripts/run scripts/cli/ios_coach.py objection list
    scripts/run scripts/cli/ios_coach.py summary
    scripts/run scripts/cli/ios_coach.py validate-personas [<file>]
    scripts/run scripts/cli/ios_coach.py validate-rubric [<file>]
Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> (dates come from it, in
the agent's time zone), --dry-run (show, write nothing).

Everything is written under skill-state/sales-coach/ in the data folder. Nothing is ever sent, booked or
shared. Words that name someone from the records, carry a phone, an email, health details or private
numbers, or promise approval, a rate, a return or an income (or call an IUL an investment, or push with a
deadline) are refused, never saved. The "say" field in every answer is the line the reply uses.

Exit codes: 0 done (including a refusal, which is an answer), 1 something to fix, 2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import coach, paths, records  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args) -> Path:
    if getattr(args, "data_dir", None):
        p = Path(args.data_dir).expanduser()
        if not paths.looks_like_data_folder(p):
            raise SystemExit(_emit({"result": "error", "message": "That folder isn't an Insured OS data folder "
                                                                    "(no settings.json)."}, 1))
        return p.resolve()
    found = paths.find_data_folder()
    if found is None:
        msg = paths.missing_folder_message() or "I can't find your Insured OS data folder."
        raise SystemExit(_emit({"result": "error", "message": msg}, 1))
    return Path(found).resolve()


def _now(args, data_dir):
    if not getattr(args, "now", None):
        return None
    zone = records._zone(records.agent_zone_name(data_dir)) if data_dir else None
    try:
        return records.parse_now(args.now, zone)
    except ValueError as exc:
        raise SystemExit(_emit({"result": "error", "message": str(exc)}, 2))


def _common(p, data=True):
    if data:
        p.add_argument("--data-dir", "--data-folder", dest="data_dir",
                       help="the data folder (default: the one Insured OS finds)")
        p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
        p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")


def build_parser():
    ap = _Parser(description="Practice, scores, the first-cases pathway, the weekly plan and the objection library.")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("score", help="add up the marks for each part of the call against the rubric")
    s.add_argument("--marks", required=True, help="part=points, comma separated (opener=2,discovery=1.5)")
    s.add_argument("--pressure-used", action="store_true", help="the agent promised something or used pressure")
    s.add_argument("--rubric", help="a rubric file (default: the skill's own)")

    s = sub.add_parser("review-check", help="may this call be reviewed? (the client's okay to be recorded)")
    _common(s)
    s.add_argument("--transcript", help="the transcript file (its recording_consent is read)")
    s.add_argument("--consent", default="", help="what the agent said: yes, no or unsure")

    s = sub.add_parser("feedback-check", help="screen feedback for private details before it is shown")
    _common(s)
    s.add_argument("--text", default="", help="the feedback, word for word")
    s.add_argument("--file", default="", help="or a file holding the feedback (- reads it from stdin)")
    s.add_argument("--transcript", default="", help="the reviewed call: its client's name is kept out too")
    s.add_argument("--client", default="", help="the client's name as the agent said it (kept out too)")

    s = sub.add_parser("log", help="log one exercise the agent really did")
    _common(s)
    s.add_argument("--focus", required=True)
    s.add_argument("--behavior", required=True, help="the one specific behavior the feedback named")
    s.add_argument("--next-exercise", required=True, help="the one next exercise")
    s.add_argument("--kind", default="roleplay", choices=coach.KINDS)
    s.add_argument("--persona", default="")
    s.add_argument("--score", default=None)
    s.add_argument("--source", default="synthetic", choices=coach.SOURCES + tuple(coach.SOURCE_ALIASES))
    s.add_argument("--learner", default="", choices=("",) + coach.LEARNERS,
                   help="default: what's on file (pathway, last practice, profile)")
    s.add_argument("--consent", default="", help="for a call review: did the client agree to be recorded")
    s.add_argument("--transcript", default="", help="for a call review: the transcript (its recording_consent is checked)")
    s.add_argument("--capped", action="store_true", help="the score tool capped this round for a promise or pressure")
    s.add_argument("--as", dest="as_name", default="", help="the first name the round was played as (never stored)")
    s.add_argument("--not-a-name", action="store_true", help="the agent confirmed a flagged word isn't a client's name")

    s = sub.add_parser("sessions", help="the practice log")
    _common(s)
    s.add_argument("--focus", default="")

    s = sub.add_parser("pathway", help="the first-cases pathway: start, show or done")
    _common(s)
    s.add_argument("action", choices=("start", "show", "done"))
    s.add_argument("--learner", default="", choices=("",) + coach.LEARNERS)
    s.add_argument("--step", default="")
    s.add_argument("--session", default="")
    s.add_argument("--applied", action="store_true", help="the agent also did the applied task")

    s = sub.add_parser("plan", help="prepare this week's coaching plan (a proposal the agent decides on)")
    _common(s)
    s.add_argument("--focus", default="", help="what the agent says is getting in the way")
    s.add_argument("--second", default="", help="a second part of the call, at most")
    s.add_argument("--sessions", type=int, default=3)
    s.add_argument("--prepared-by", default="claude", choices=coach.PREPARERS,
                   help="who prepared it (claude, the agent's assistant, or the agent)")
    s.add_argument("--learner", default="", choices=("",) + coach.LEARNERS)
    s.add_argument("--revise", action="store_true", help="replace this week's plan with a new one")

    s = sub.add_parser("plan-status", help="the agent's decision on the plan")
    _common(s)
    s.add_argument("--status", required=True, choices=coach.PLAN_STATES[1:])
    s.add_argument("--week", default="")
    s.add_argument("--reason", default="")
    s.add_argument("--learner", default="", choices=("",) + coach.LEARNERS)

    s = sub.add_parser("objection", help="the objection library: add or list")
    _common(s)
    s.add_argument("action", choices=("add", "list"))
    s.add_argument("--objection", default="")
    s.add_argument("--answer", default="")
    s.add_argument("--source", default="synthetic", choices=coach.SOURCES + tuple(coach.SOURCE_ALIASES))
    s.add_argument("--worked", default="unknown", choices=("yes", "no", "unknown"))
    s.add_argument("--consent", default="")
    s.add_argument("--transcript", default="", help="for an objection from a real call: the transcript")
    s.add_argument("--as", dest="as_name", default="", help="the first name the round was played as (never stored)")
    s.add_argument("--not-a-name", action="store_true", help="the agent confirmed a flagged word isn't a client's name")

    s = sub.add_parser("script-gate", help="may words be written for this real client? (license, state, stops)")
    _common(s)
    s.add_argument("--person-id", default="")
    s.add_argument("--name", default="")
    s.add_argument("--learner", default="", choices=("",) + coach.LEARNERS)
    s.add_argument("--licensed-in", default="",
                   help="only when the profile has no states yet: the state(s) the agent says they're licensed in")

    s = sub.add_parser("refusal", help="the general words for declining a line (never repeats the claim)")
    s.add_argument("--text", required=True, help="the line the agent asked to use")

    s = sub.add_parser("intro", help="the one sentence before a role-play")
    s.add_argument("--persona", required=True)
    s.add_argument("--as", dest="as_name", default="", help="the first name the agent asked you to play (\"play Karen\")")

    s = sub.add_parser("summary", help="the agent's own practice in numbers, nothing shared")
    _common(s)

    s = sub.add_parser("validate-personas", help="check the persona file")
    s.add_argument("file", nargs="?")
    s = sub.add_parser("validate-rubric", help="check the rubric file")
    s.add_argument("file", nargs="?")
    return ap


def _marks(text: str):
    out = {}
    for part in str(text).split(","):
        if not part.strip():
            continue
        if "=" not in part:
            raise coach.CoachError("Marks look like opener=2,discovery=1.5.")
        k, v = part.split("=", 1)
        if k.strip() in out:
            raise coach.CoachError("%s is marked twice." % k.strip())
        out[k.strip()] = v.strip()
    return out


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        if args.cmd == "score":
            return _emit(coach.score(_marks(args.marks), pressure_used=args.pressure_used, rubric_path=args.rubric))
        if args.cmd == "validate-personas":
            r = coach.validate_personas(args.file)
            return _emit(r, 0 if r["result"] == "ok" else 1)
        if args.cmd == "validate-rubric":
            r = coach.validate_rubric(args.file)
            return _emit(r, 0 if r["result"] == "ok" else 1)
        if args.cmd == "refusal":
            return _emit(coach.refusal(args.text))
        if args.cmd == "intro":
            return _emit(coach.persona_intro(args.persona, args.as_name))
        if args.cmd == "review-check" and not args.data_dir:
            return _emit(coach.review_check(args.transcript, args.consent))
        data = _folder(args)
        now = _now(args, data)
        if args.cmd == "review-check":
            return _emit(coach.review_check(args.transcript, args.consent, data_dir=data))
        if args.cmd == "feedback-check":
            text = args.text
            if args.file == "-":
                text = sys.stdin.read()
            elif args.file:
                fp = Path(args.file)
                if not fp.is_file():
                    raise coach.CoachError("I can't find that feedback file.")
                raw = fp.read_bytes()
                if b"\x00" in raw:
                    raise coach.CoachError("That file isn't text.")
                text = raw.decode("utf-8", errors="replace")
            r = coach.feedback_check(data, text, transcript=args.transcript or None, client=args.client)
            return _emit(r, 0)
        if args.cmd == "log":
            return _emit(coach.log_session(data, args.focus, args.behavior, args.next_exercise, kind=args.kind,
                                           persona=args.persona, score_value=args.score, source=args.source,
                                           learner=args.learner, consent=args.consent, now=now, dry_run=args.dry_run,
                                           transcript=args.transcript or None, capped=args.capped,
                                           not_a_name=args.not_a_name, as_name=args.as_name))
        if args.cmd == "sessions":
            rows = coach.sessions(data, args.focus)
            return _emit({"result": "ok", "count": len(rows), "sessions": rows})
        if args.cmd == "pathway":
            if args.action == "start":
                return _emit(coach.pathway_start(data, learner=args.learner, now=now, dry_run=args.dry_run))
            if args.action == "show":
                coach._remember_learner(data, args.learner, args.dry_run, now)
                return _emit(coach.pathway_show(data, now=now, learner=args.learner))
            coach._remember_learner(data, args.learner, args.dry_run, now)
            return _emit(coach.pathway_done(data, args.step, args.session, applied=args.applied, now=now,
                                            dry_run=args.dry_run))
        if args.cmd == "plan":
            return _emit(coach.plan_week(data, focus=args.focus, second=args.second, sessions_per_week=args.sessions,
                                         prepared_by=args.prepared_by, learner=args.learner, now=now,
                                         revise=args.revise, dry_run=args.dry_run))
        if args.cmd == "plan-status":
            coach._remember_learner(data, args.learner, args.dry_run, now)
            return _emit(coach.plan_status(data, args.status, week=args.week, reason=args.reason, now=now,
                                           dry_run=args.dry_run))
        if args.cmd == "objection":
            if args.action == "list":
                return _emit(coach.objection_list(data))
            return _emit(coach.objection_add(data, args.objection, args.answer, source=args.source, worked=args.worked,
                                             consent=args.consent, now=now, dry_run=args.dry_run,
                                             transcript=args.transcript or None, not_a_name=args.not_a_name,
                                             as_name=args.as_name))
        if args.cmd == "script-gate":
            return _emit(coach.script_gate(data, person_id=args.person_id, name=args.name, learner=args.learner,
                                           licensed_in=args.licensed_in, now=now))
        if args.cmd == "summary":
            return _emit(coach.summary(data, now=now))
    except coach.CoachError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    return 2


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_coach")
    sys.exit(main())
