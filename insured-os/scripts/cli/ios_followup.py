"""The follow-up tool (follow-up skill): next actions from what really happened, drafts with clear
outcomes, and CRM copies that can be finished later.

Run through the launcher from the plugin root, for example:
    scripts/run scripts/cli/ios_followup.py start --kind quote --person-id PA-L-003 --event-date 2026-11-11
    scripts/run scripts/cli/ios_followup.py queue
    scripts/run scripts/cli/ios_followup.py sync
    scripts/run scripts/cli/ios_followup.py outcome --kind snooze --person-id PA-L-003 --until 2026-11-20
    scripts/run scripts/cli/ios_followup.py task --person-id PA-002 --text "Call Karen back" --due 2026-11-19 \
        --source-event "meeting:2026-11-16-johnson" --source-skill meetings
    scripts/run scripts/cli/ios_followup.py done --task-id T-1a2b3c4d5e --ref "agent said 2026-11-17: dropped off the forms"
    scripts/run scripts/cli/ios_followup.py when "thursday"
    scripts/run scripts/cli/ios_followup.py dates --kind no_show --start 2026-11-16
    scripts/run scripts/cli/ios_followup.py drafts
    scripts/run scripts/cli/ios_followup.py draft-save --to "Marcus Reed" --person-id PA-L-003 --channel email \
        --subject "Your quote" --purpose quote --check-result pass --check-ref "2026-11-16T15:00:02Z PA-L-003" <<'EOF'
    Hi Marcus, ...
    EOF
    scripts/run scripts/cli/ios_followup.py draft-status --file drafts/pending/<file>.md --status rejected --reason "..."
    scripts/run scripts/cli/ios_followup.py draft-outcome --file drafts/pending/<file>.md --result sent
    scripts/run scripts/cli/ios_followup.py ops-record --action upsert_contact --target PA-L-003 \
        --source-event "quote:PA-L-003:2026-11-11" --phase failed --reason "CRM said not found"
    scripts/run scripts/cli/ios_followup.py ops-pending

Common options: --data-dir (else Insured OS finds the folder), --now <ISO time> and --today <date> to stand
in for the clock, --dry-run to write nothing. JSON is always printed, on one line.

What it writes: tasks.csv at the data folder's top (add-only, newest line per task wins), a draft file in
drafts/pending/ (only wording whose check is in the compliance log), logs/operations.jsonl (add-only), and,
for a "not interested" or "bad number" outcome, the lead's status. Before its first write it brings the
folder to data version 2 (add-only, see insured_os/migrate.py; `migrate` shows what that does). It never sends, books or schedules anything, and it never records
a stop (that's ios_optout.py) or consent (ios_consent.py).

Exit codes: 0 done (a refusal with a plain reason is still 0 with "result": "refused"), 1 the folder or a
file can't be read or written, 2 bad arguments.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_CLI = Path(__file__).resolve().parent
_SCRIPTS = _CLI.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import drafts, followups, migrate, operations, paths, records, sequences  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


_DATA_DIR = None


def _emit(obj, code=0):
    if _DATA_DIR is not None and isinstance(obj, dict):
        try:
            note = migrate.take_upgrade_notice(_DATA_DIR)
        except Exception:  # noqa: BLE001  a notice never stops the answer
            note = None
        if note:
            added = []
            steps = " ".join(note.get("steps") or [])
            if "tasks.csv" in steps:
                added.append("a task list for follow-ups")
            if "operations.jsonl" in steps:
                added.append("a log of what was copied where")
            what = " and ".join(added) if added else "a note of its new version"
            obj["upgraded"] = dict(note, say="I added %s to your folder. Nothing else changed." % what)
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    return code


def _folder(args) -> Path:
    if args.data_dir:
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
    zone = records._zone(records.agent_zone_name(data_dir))
    try:
        return records.parse_now(args.now, zone)
    except ValueError as exc:
        raise SystemExit(_emit({"result": "error", "message": str(exc)}, 2))


def _who(args):
    return dict(person_id=args.person_id, phone=args.phone, email=args.email, name=args.name)


def _add_common(p, person=True):
    p.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    p.add_argument("--now", help="the time to treat as now (2026-11-16T09:10:00-05:00)")
    p.add_argument("--today", help="the date to treat as today in your time zone (2026-11-16)")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    if person:
        p.add_argument("--person-id", help="their lead or person id")
        p.add_argument("--phone", help="their phone number")
        p.add_argument("--email", help="their email address")
        p.add_argument("--name", help="their full name (must match exactly one person)")


def build_parser():
    ap = _Parser(description="Follow-ups from what really happened: tasks, drafts and CRM copies.")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("start", help="plan a sequence from the real event that started it")
    _add_common(s)
    s.add_argument("--kind", required=True, help="new_lead, no_show, quote or nurture")
    s.add_argument("--event-date", required=True, help="the day it happened (inquiry, missed meeting, quote)")
    s.add_argument("--channel", default="", help="the channel, when the agent named one")
    s.add_argument("--restart", action="store_true", help="a new real event starts the sequence over")

    t = sub.add_parser("task", help="add one task (a handoff from meetings, case-tracker or the agent)")
    _add_common(t)
    t.add_argument("--text", required=True)
    t.add_argument("--due", help="the day it's due (blank: blocked until there's a date)")
    t.add_argument("--source-event", required=True, help="the event it came from, stable across reruns")
    t.add_argument("--source-skill", default="follow-up")
    t.add_argument("--source-ref", default="")
    t.add_argument("--owner", default="", help="who does it (blank: shown as blocked, no owner yet)")
    t.add_argument("--case-id", default="")
    t.add_argument("--channel", default="")
    t.add_argument("--purpose", default="")
    t.add_argument("--blocked", default="", help="what's missing, when it can't be done yet")
    t.add_argument("--also", action="store_true", help="add it even though a similar task is open for them")

    d = sub.add_parser("done", help="mark a non-touch task done with the proof")
    _add_common(d, person=False)
    d.add_argument("--task-id", required=True)
    d.add_argument("--ref", required=True)

    o = sub.add_parser("outcome", help="record what really happened: " + ", ".join(followups.DISPOSITIONS))
    _add_common(o)
    o.add_argument("--kind", required=True)
    o.add_argument("--until", help="for snooze and waiting: the day it comes back")
    o.add_argument("--reason", default="")
    o.add_argument("--task-id", default="")
    o.add_argument("--all", action="store_true", help="snooze or wait: move every open follow-up for them")

    y = sub.add_parser("sync", help="bring tasks up to date with the touch log (sends, calls, replies)")
    _add_common(y)

    q = sub.add_parser("queue", help="what's overdue, due, coming up, waiting, snoozed and blocked")
    _add_common(q, person=False)
    q.add_argument("--days", type=int, default=7, help="how far ahead 'coming up' looks (default 7)")

    mirror = sub.add_parser("tasks-mirror", help="preview current Tasks rows for a supported CRM")
    _add_common(mirror, person=False)

    w = sub.add_parser("when", help="turn a day said in words into a date (or say it's unclear)")
    _add_common(w, person=False)
    w.add_argument("words")
    w.add_argument("--past", action="store_true", help="a day that already happened (when the quote went out)")

    ds = sub.add_parser("dates", help="the days a sequence falls on")
    _add_common(ds, person=False)
    ds.add_argument("--kind", required=True)
    ds.add_argument("--start", required=True)

    dl = sub.add_parser("drafts", help="pending drafts and where each really stands")
    _add_common(dl, person=False)
    dl.add_argument("--all", action="store_true", help="include sent, turned down and cancelled ones")

    sv = sub.add_parser("draft-save", help="save checked words in the pending draft format (words on stdin)")
    _add_common(sv, person=False)
    sv.add_argument("--to", required=True)
    sv.add_argument("--person-id", default="")
    sv.add_argument("--channel", required=True)
    sv.add_argument("--subject", default="")
    sv.add_argument("--purpose", default="follow_up")
    sv.add_argument("--check-result", required=True)
    sv.add_argument("--check-ref", required=True)
    sv.add_argument("--warnings", default="", help="warning codes for a warn result, comma separated")
    sv.add_argument("--task-id", default="")
    sv.add_argument("--text-file", help="read the words from this file instead of stdin (only inside the data "
                                        "folder's drafts/)")

    st = sub.add_parser("draft-status", help="approved, rejected, revision_required, cancelled")
    _add_common(st, person=False)
    st.add_argument("--file", required=True)
    st.add_argument("--status", required=True)
    st.add_argument("--reason", default="")

    oc = sub.add_parser("draft-outcome", help="sent, failed or outcome_unknown")
    _add_common(oc, person=False)
    oc.add_argument("--file", required=True)
    oc.add_argument("--result", required=True)
    oc.add_argument("--reason", default="")
    oc.add_argument("--ref", default="")
    oc.add_argument("--without-okay", action="store_true",
                    help="sent: the agent sent a draft that was never approved here (needs --reason)")

    mg = sub.add_parser("migrate", help="show or make the add-only upgrade to data version 2")
    _add_common(mg, person=False)
    mg.add_argument("--apply", action="store_true", help="make it (without this, only show what it would do)")

    orc = sub.add_parser("ops-record", help="one step of a local save, CRM copy or outside action")
    _add_common(orc, person=False)
    orc.add_argument("--action", required=True)
    orc.add_argument("--target", required=True)
    orc.add_argument("--source-event", required=True)
    orc.add_argument("--phase", required=True, help=", ".join(operations.PHASES))
    orc.add_argument("--receipt", default="")
    orc.add_argument("--reason", default="")
    orc.add_argument("--agent-ok", action="store_true", help="the agent said to try again past the limit")

    op = sub.add_parser("ops-pending", help="CRM copies and outside actions not finished yet")
    _add_common(op, person=False)
    return ap


def _say_queue(qv) -> list:
    lines = []
    for key, word in (("overdue", "overdue"), ("due_today", "due today"), ("upcoming", "coming up"),
                      ("waiting", "waiting on someone"), ("snoozed", "snoozed"), ("blocked", "blocked")):
        if qv.get(key):
            lines.append("%d %s" % (len(qv[key]), word))
    missed = sum(int(i.get("missed_before") or 0) for k in ("overdue", "due_today", "upcoming")
                 for i in qv.get(k) or [])
    if missed:
        lines.append("%d missed earlier" % missed)
    return lines


def _overdue_line(qv) -> str:
    """The one honest line about overdue work: missed steps count, so "nothing is overdue" is said only when
    nothing is overdue and nothing was missed."""
    missed = sum(int(i.get("missed_before") or 0) for k in ("overdue", "due_today", "upcoming")
                 for i in qv.get(k) or [])
    if qv.get("overdue") or missed:
        n = len(qv.get("overdue") or []) + missed
        return "%d follow-up%s %s overdue or missed." % (n, "" if n == 1 else "s", "is" if n == 1 else "are")
    return "Nothing is overdue."


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 2
    if args.cmd == "dates":
        try:
            data_dir = Path(args.data_dir).resolve() if args.data_dir else None
            days = sequences.sequence_dates(args.kind, args.start, data_dir=data_dir)
            offsets, src, notes = sequences.offsets_for(args.kind, data_dir)
        except ValueError as exc:
            return _emit({"result": "error", "message": str(exc)}, 2)
        return _emit({"result": "ok", "kind": sequences.normalize_kind(args.kind), "timing": src,
                      "offsets": offsets, "dates": [d.isoformat() for d in days],
                      "dates_words": [followups.weekday_words(d) for d in days], "notes": notes})
    global _DATA_DIR
    data_dir = _folder(args)
    _DATA_DIR = data_dir
    now = _now(args, data_dir)
    try:
        if args.cmd == "when":
            t = followups.today_for(data_dir, args.today, now)
            return _emit(followups.resolve_when(args.words, t, past=args.past))
        if args.cmd == "start":
            return _emit(followups.start_sequence(data_dir, args.kind, event_date=args.event_date, today=args.today,
                                                  restart=args.restart, channel=args.channel, now=now,
                                                  dry_run=args.dry_run, **_who(args)))
        if args.cmd == "task":
            return _emit(followups.add_task(data_dir, args.text, due=args.due, source_event_id=args.source_event,
                                            source_skill=args.source_skill, source_ref=args.source_ref,
                                            owner=args.owner, case_id=args.case_id, channel=args.channel,
                                            purpose=args.purpose, blocked_reason=args.blocked, also=args.also, now=now,
                                            dry_run=args.dry_run, **_who(args)))
        if args.cmd == "done":
            return _emit(followups.complete_task(data_dir, args.task_id, args.ref, now=now, dry_run=args.dry_run))
        if args.cmd == "outcome":
            res = followups.record_outcome(data_dir, args.kind, until=args.until, reason=args.reason,
                                           task_id=args.task_id, today=args.today, now=now,
                                           dry_run=args.dry_run, all_tasks=args.all, **_who(args))
            return _emit(res)
        if args.cmd == "sync":
            who = _who(args)
            return _emit(followups.sync(data_dir, now=now, dry_run=args.dry_run,
                                        **(who if any(who.values()) else {})))
        if args.cmd == "queue":
            qv = followups.queue(data_dir, today=args.today, horizon_days=args.days, now=now)
            qv["say"] = _say_queue(qv)
            qv["overdue_line"] = _overdue_line(qv)
            return _emit(qv)
        if args.cmd == "tasks-mirror":
            return _emit(followups.mirror_rows(data_dir))
        if args.cmd == "drafts":
            t = followups.today_for(data_dir, args.today, now)
            items = drafts.list_drafts(data_dir, now=now, today=t, include_closed=args.all)
            return _emit({"result": "ok", "drafts": items, "summary": drafts.summary(data_dir, now=now, today=t)})
        if args.cmd == "draft-save":
            if args.text_file:
                tf = Path(args.text_file)
                if not tf.is_absolute():
                    tf = data_dir / tf
                try:
                    tf.resolve().relative_to((data_dir / "drafts").resolve())
                except ValueError:
                    return _emit({"result": "refused", "message": "--text-file has to be inside your data "
                                                                  "folder's drafts/ folder."})
                text = tf.read_text(encoding="utf-8")
            else:
                text = sys.stdin.read()
            warnings = [w.strip() for w in args.warnings.split(",") if w.strip()]
            return _emit(drafts.save(data_dir, text, args.to, args.person_id, args.channel, args.purpose,
                                     args.check_result, args.check_ref, subject=args.subject, warnings=warnings,
                                     task_id=args.task_id, now=now, dry_run=args.dry_run))
        if args.cmd == "draft-status":
            return _emit(drafts.set_status(data_dir, args.file, args.status, reason=args.reason, now=now,
                                           dry_run=args.dry_run))
        if args.cmd == "draft-outcome":
            return _emit(drafts.record_outcome(data_dir, args.file, args.result, reason=args.reason, ref=args.ref,
                                               now=now, without_okay=args.without_okay, dry_run=args.dry_run))
        if args.cmd == "migrate":
            if args.apply and not args.dry_run:
                return _emit(dict(migrate.ensure_current(data_dir), result="ok"))
            return _emit(dict(migrate.plan(data_dir), result="preview"))
        if args.cmd == "ops-record":
            res = operations.record(data_dir, args.action, args.target, args.source_event, args.phase,
                                    receipt=args.receipt, reason=args.reason, agent_ok=args.agent_ok, now=now,
                                    dry_run=args.dry_run)
            res["result"] = "recorded" if res.get("written") else ("dry run" if args.dry_run else "unchanged")
            return _emit(res)
        if args.cmd == "ops-pending":
            items = operations.pending(data_dir)
            return _emit({"result": "ok", "pending": items, "count": len(items),
                          "partial": any(i["phase"] in ("local_saved", "crm_pending", "failed") for i in items)})
    except (followups.FollowUpError, drafts.DraftError, operations.JournalError, migrate.MigrationError) as exc:
        return _emit({"result": "refused", "message": str(exc)})
    except records.UnreadableFileError as exc:
        return _emit({"result": "error", "message": str(exc)}, 1)
    except ValueError as exc:
        return _emit({"result": "error", "message": str(exc)}, 2)
    except OSError as exc:
        return _emit({"result": "error", "message": "I couldn't read or save a file: %s" % exc}, 1)
    return 2


if __name__ == "__main__":
    # In the public shell this tool needs a signed-in pass (insured_os/pass_gate.py); in the full plugin it does nothing.
    from insured_os import pass_gate
    pass_gate.require_pass("ios_followup")
    raise SystemExit(main())
