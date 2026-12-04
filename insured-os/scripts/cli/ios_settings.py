"""Read and change settings.json in the agent's Insured OS data folder.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_settings.py --show
    scripts/run scripts/cli/ios_settings.py --mark-step crm
    scripts/run scripts/cli/ios_settings.py --later import_book
    scripts/run scripts/cli/ios_settings.py --set crm.sheet_url=https://... --set crm.status=connected
    scripts/run scripts/cli/ios_settings.py --next-step
    scripts/run scripts/cli/ios_settings.py --next
    scripts/run scripts/cli/ios_settings.py --next --new-conversation
    scripts/run scripts/cli/ios_settings.py --infer-progress --resume
    scripts/run scripts/cli/ios_settings.py --confirm-inferred crm,import_book
    scripts/run scripts/cli/ios_settings.py --set setup_lane=fast
    scripts/run scripts/cli/ios_settings.py --set claude_experience=new
    scripts/run scripts/cli/ios_settings.py --set compliance_mode=safest-defaults
    scripts/run scripts/cli/ios_settings.py --set backup.frequency=daily
    scripts/run scripts/cli/ios_settings.py --set routines.offered=true
    scripts/run scripts/cli/ios_settings.py --set setup_nudges=off
    scripts/run scripts/cli/ios_settings.py --set python_install_offer=off
    scripts/run scripts/cli/ios_settings.py --set 'client_message_tools=["slack"]'
    scripts/run scripts/cli/ios_settings.py --progress
    scripts/run scripts/cli/ios_settings.py --progress-page
    scripts/run scripts/cli/ios_settings.py --check-value npn=0000000 --check-value phone=555-555-5555
Add --data-dir "<folder>" to point at a folder; otherwise Insured OS finds it.
--data-dir must already be an Insured OS folder (settings.json from Insured
OS plus a logs folder). Anything else is refused, so a slip like naming the
parent folder never turns that parent into a second "Insured OS folder".
ios_init.py is the one script that makes a new folder. --create skips the
check, for an imported folder the agent has said is theirs.

--show prints settings.json as JSON with extra keys that are only printed,
never saved: "skipped" (the steps on setup_later, in setup order) and, when
it isn't empty, "skipped_note"; "safest_settings" (true while the fast
lane's safest compliance settings stand in for the compliance profile).

--set values are read as JSON when they are valid JSON (true, 3, ["a"],
{"k": 1}), otherwise as plain text. Keys can be dotted (crm.sheet_url).
--set never changes setup progress: setup_progress (and any
setup_progress.<step>), setup_later, and the folder's own insured_os and
data_version keys are refused (exit 2, nothing saved). Only --mark-step,
--later and --confirm-inferred change progress, so a step is never marked
done without the check that goes with it.
These keys are checked before anything is saved:
  setup_lane       fast (Quick setup), full, one-job (Fix one thing first)
                   or blank (--set setup_lane=)
  mode             solo, owner or team
  crm.type         claude-sheets, google-sheets, local-csv, current,
                   gohighlevel, hubspot or other
  setup_nudges     on or off ("stop reminding me" is off)
  claude_experience new, some, daily or blank: how well the agent knows
                   Claude (D31); it sets how much setup explains
  backup.method    sync, plugin, none or blank (D46)
  backup.provider  onedrive, icloud, google-drive, dropbox, none or blank
  backup.keep      a whole number, 1 or more, or blank for the frequency's
                   default (twice-daily and daily 14, every-3-days 10,
                   weekly 8, none chosen 8)
  backup.frequency twice-daily, daily, every-3-days, weekly or blank (D-B)
  routines.offered true or false (D-D); routines.created is written by
                   ios_routines.py record
  checkins_offer   on or off (D51: "stop asking" about check-ins is off)
  compliance_mode  safest-defaults or blank. safest-defaults never marks
                   the compliance profile done: it goes on setup_later (so
                   the compliance check keeps its strictest defaults, and it
                   is offered again later), and --progress shows it as
                   "using the safest settings".

--mark-step compliance_profile is refused (exit 2) while
rules/compliance-profile.md is still blank (no states, no texting provider,
no registered number): the step is marked only after the agent has really
gone through it. --later compliance_profile, or --set
compliance_mode=safest-defaults, is what to use until then.
--mark-step interview is refused (exit 2) while agent/profile.md has no
name, licensed states, products or time zone (F6); in Fix one thing first
(setup_lane one-job) the short interview needs only the name and states.
--mark-step system_check runs the system check for this folder first and
is refused (exit 2) unless it says ready (F3).

There is no license_key step or key any more (D-A). An older settings.json
that still has one reads fine; the key is ignored and dropped on the next
save.

--infer-progress no longer marks anything (D30). It works out which setup
steps the files suggest are done and prints them as "proposed" (step,
label, reason) for setup to confirm with the agent in one line. The
compliance profile is never proposed, and neither is a step that's already
marked or skipped. It still brings an older settings.json up to today's
shape (adding keys only), so it isn't a read-only call. After the agent
says yes, --confirm-inferred STEP[,STEP...] marks those steps done. It
works the inference out again first and refuses (exit 2, nothing marked)
any step the files don't propose right now, and always compliance_profile,
connect_tools and first_win (they're never worked out from files).

--next prints the next setup turn as JSON: step, plain_name,
progress_line, say_first, ask (one question as header/question/options, or
"questions" with several for one AskUserQuestion call; null when the step
asks nothing), after_answer (the commands to run after saving the answer,
for this lane), skip_command, offer_tour, and detected_time_zone on the
interview step. say_first only welcomes the agent back with
--new-conversation (setup picking up in a new conversation, F12); its words
and the Approvals question follow --surface (cowork is Claude's desktop app;
default: best guess).

--resume prints JSON for setup to say where it's picking up: next_step
(lane-aware; once Quick setup is done, the next most useful "finish
later" step), label, minutes, minutes_left, done, later, lane,
progress_line, proposed (as above, empty unless --infer-progress ran),
inferred (always {} now; kept so older callers don't break) and
inferred_note. minutes_left is the progress line's own figure, so the two
always agree.

--progress prints JSON for the progress line (see settings.progress):
lane, lane_name, phase, done, skipped, safest, left, step_number,
step_total, bar_done, bar_total, minutes_left, optional, optional_minutes,
bar, line, steps ({key, label, state, minutes, ...} with state done, now,
next, later or not_in_lane), page_path, can_do_now, nudges, before_lane,
lane_minutes, next_most_useful. line is the one sentence to show, e.g.
  Step 3 of 7: your brand voice. About 10 minutes left.
  Next: choose how you'd like to set up. Quick setup takes about 15 minutes, full setup about 45.
  Quick setup is done. Full setup has 3 more steps, about 30 minutes, whenever you like.
  Your first job is set up.
  Setup is done.

--progress-page writes <data folder>/setup-progress.html (a designed,
self-contained checklist page, replaced each time) and prints JSON:
{"page": path, "line": the progress line}. Once the page exists, every
--set, --mark-step, --later and --confirm-inferred rewrites it, so it's
always current. If that rewrite fails, the change is still saved and a
plain warning goes to stderr.

--check-value KEY=VALUE (repeatable) checks an answer for a placeholder
before setup saves it. Keys: npn, license_number, phone, email,
mailing_address, zip. Prints {"key", "ok", "reason", "ask_once", "advice"}
for one check, or a list of them for several. It's advice, never a block:
ok false means ask the agent once, in plain words; if they say it's right,
save it as given. It never saves anything, never stops a --set, and needs
no data folder when it's the only action.

Several actions can go in one call. They run in this order:
--infer-progress, --set, --confirm-inferred, --mark-step, --later, then
--show, --next-step, --resume, --progress, --progress-page and
--check-value print their results, in that order. Use one JSON-printing
flag per call when you read the output as JSON.

Exit codes: 0 done, 1 something is wrong (no folder, broken file),
2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths, settings  # noqa: E402


class BadArgs(Exception):
    """Arguments that can't be used. The message is plain words."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _parse_value(raw: str):
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _parse_set(item: str):
    if "=" not in item:
        raise BadArgs("--set needs KEY=VALUE, for example crm.sheet_url=https://example.com/sheet")
    key, raw = item.split("=", 1)
    key = key.strip()
    parts = [p.strip() for p in key.split(".")]
    if not key or any(not p for p in parts):
        raise BadArgs("--set needs a key before the =, for example crm.status=connected")
    return parts, _parse_value(raw)


def _apply_set(current: dict, parts, value) -> None:
    if parts[0] in settings.PREFERENCE_SWITCHES and (len(parts) != 1 or value not in ("on", "off")):
        raise BadArgs("Choose on or off for that preference.")
    if parts[0] == "first_job" and (len(parts) != 1 or
            not isinstance(value, str) or (value and value not in settings.FIRST_JOBS)):
        raise BadArgs("Choose follow-ups, pending-cases, old-leads or my-day.")
    if parts[0] == "python_install_offer" and (len(parts) != 1 or value not in ("on", "off")):
        raise BadArgs("Choose on or off for the Python installation offer.")
    if parts == ["mode"] and value not in settings.MODES:
        raise BadArgs("mode can be solo, owner or team.")
    if parts == ["crm", "type"] and value not in settings.CRM_TYPES:
        raise BadArgs("crm.type can be %s." % ", ".join(settings.CRM_TYPES))
    if parts[0] == "routines" and len(parts) == 2 and parts[1] == "offered" and not isinstance(value, bool):
        raise BadArgs("routines.offered can be true or false.")
    if parts[0] == "client_message_tools":
        if len(parts) != 1 or not isinstance(value, list) or any(
                not isinstance(fragment, str) or not fragment.strip() for fragment in value):
            raise BadArgs('Use a list of tool names, like --set \'client_message_tools=["slack"]\'.')
        value = list(dict.fromkeys(fragment.strip().lower() for fragment in value))
    node = current
    for i, part in enumerate(parts[:-1]):
        nxt = node.get(part)
        if nxt is None:
            nxt = {}
            node[part] = nxt
        elif not isinstance(nxt, dict):
            raise BadArgs("%s is a single value, so it can't hold %s."
                          % (".".join(parts[:i + 1]), ".".join(parts)))
        node = nxt
    node[parts[-1]] = value


# --set never touches these: progress changes only through --mark-step, --later and --confirm-inferred,
# and the folder's marker keeps it recognised as an Insured OS folder.
PROTECTED_KEYS = ("setup_progress", "setup_later", settings.MARKER_KEY, "data_version")


def _check_protected(parts) -> None:
    if parts[0] in ("setup_progress", "setup_later"):
        raise BadArgs("--set can't change %s. Use --mark-step, --later or --confirm-inferred for setup steps, so "
                      "a step is only marked done once it really is." % ".".join(parts))
    if parts[0] == "routines" and parts[1:] != ["offered"]:
        raise BadArgs("Routines are saved one at a time once they're made, with the routines tool's record "
                      "command, so --set can change only routines.offered.")
    if parts[0] in settings.RETIRED_KEYS:
        raise BadArgs("There's no license key any more: the Insured OS account is checked through its "
                      "account connection each session, so nothing is saved here.")
    if parts[0] in PROTECTED_KEYS:
        raise BadArgs("--set can't change %s: it's how Insured OS knows this is its folder." % ".".join(parts))


def _profile_blank(data_dir) -> bool:
    """True while rules/compliance-profile.md has nothing real in it (the seed file says "not registered")."""
    from insured_os import records
    from insured_os.compliance import rules
    try:
        prof = records.read_compliance_profile(data_dir)
    except Exception:  # noqa: BLE001  a file that can't be read isn't a finished profile
        return True
    return not rules.profile_has_content(prof)


def _check_step(step: str) -> str:
    step = step.strip()
    if step not in settings.SETUP_STEPS:
        raise BadArgs("%s isn't a setup step. The steps are: %s." % (step, ", ".join(settings.SETUP_STEPS)))
    return step


def _find_folder(arg, create=False):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            return None, "There's no folder at %s." % target
        if not create and paths.settings_damaged(target):
            return None, ("The settings.json in %s is damaged, so I didn't change anything. Your clients and logs "
                          "are fine. Ask the agent, then repair it with ios_init.py --path \"%s\" "
                          "--repair-settings." % (target, target))
        if not create and not paths.looks_like_data_folder(target):
            # Saving here would plant an Insured OS settings.json in the wrong
            # folder (a parent "My Drive", say), and Cowork would then read that
            # folder, with no opt-outs, instead of the real one.
            return None, ("%s isn't an Insured OS folder (it has no Insured OS settings.json and no "
                          "logs folder), so I didn't change anything. If it's the folder inside it you "
                          "meant, use that one. If this really is the folder for your Insured OS data, "
                          "run ios_init.py --path with it first; that fills in what's missing without "
                          "touching your files. (Setup can also add --create when the agent has said "
                          "this is their folder.)" % target)
        return target, ""
    found = paths.find_data_folder()
    if found is not None:
        return found, ""
    info = paths.explain_data_folder()
    if info["source"] in paths.MANY_SOURCES:
        return None, info["message"] + " Found: " + ", ".join(info["candidates"])
    if info["source"] == paths.SOURCE_SETTINGS_DAMAGED:
        return None, info["message"]
    return None, ("I can't find your Insured OS folder yet. Run setup to make it, "
                  "or pass --data-dir with the folder.")


SKIPPED_NOTE = ("These steps were skipped for later. They show true in setup_progress only so "
                "setup can move on. They aren't finished: offer to do them.")


def show_view(current: dict) -> dict:
    """What --show prints: settings.json as saved, plus a "skipped" list
    (the steps on setup_later, in setup order) so a skipped step's true in
    setup_progress is never read as finished, and "safest_settings". The
    extra keys are never saved."""
    view = dict(current)
    view["skipped"] = settings.later_steps(current)
    if view["skipped"]:
        view["skipped_note"] = SKIPPED_NOTE
    view["safest_settings"] = settings.using_safest_settings(current)
    return view


LANE_KEYS = ("setup_lane", "setup_nudges", "compliance_mode", "claude_experience")


def _normalise_lane_value(key: str, value):
    """Friendly spellings: FAST -> fast, true/false -> on/off for nudges."""
    if key == "setup_nudges" and isinstance(value, bool):
        return "on" if value else "off"
    if key in ("setup_lane", "setup_nudges", "claude_experience") and isinstance(value, str):
        return value.strip().lower()
    if key == "compliance_mode" and isinstance(value, str):
        return value.strip()
    return value


def _normalise_backup_value(parts, value):
    """Friendly spellings: SYNC -> sync, OneDrive -> onedrive, true/false ->
    on/off for checkins_offer, "8" -> 8 for backup.keep."""
    if parts == ["checkins_offer"]:
        if isinstance(value, bool):
            return "on" if value else "off"
        return value.strip().lower() if isinstance(value, str) else value
    if parts in (["mode"], ["crm", "type"]) and isinstance(value, str):
        return value.strip().lower()
    if len(parts) == 2 and parts[0] == "backup":
        if parts[1] in ("method", "provider", "frequency") and isinstance(value, str):
            return value.strip().lower()
        if parts[1] == "keep" and isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    return value


def _backup_problems(current: dict, sets) -> list:
    """settings.check_backup_values on just the backup keys a --set touched
    (the whole backup object when it was set at once), plus checkins_offer."""
    picked = {}
    for parts, _value in sets:
        if parts[0] == "checkins_offer":
            picked["checkins_offer"] = current.get("checkins_offer")
        elif parts[0] == "backup":
            backup = current.get("backup")
            if len(parts) == 1 or not isinstance(backup, dict):
                picked["backup"] = backup
            elif "backup" not in picked or isinstance(picked["backup"], dict):
                chosen = picked.setdefault("backup", {})
                if isinstance(chosen, dict) and parts[1] in backup:
                    chosen[parts[1]] = backup[parts[1]]
    return settings.check_backup_values(picked)


def _split_steps(items):
    out = []
    for item in items:
        for part in item.split(","):
            if part.strip():
                out.append(_check_step(part))
    return out


def _parse_check(item: str):
    if "=" not in item:
        raise BadArgs("--check-value needs KEY=VALUE, for example npn=1234567")
    key, value = item.split("=", 1)
    key = key.strip().lower()
    if key not in settings.CHECK_KEYS:
        raise BadArgs("--check-value can check %s, not %s." % (", ".join(settings.CHECK_KEYS), key or "a blank key"))
    return key, value


def main(argv=None) -> int:
    parser = _Parser(description="Read and change Insured OS settings.json.")
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--show", action="store_true",
                        help="print settings.json as JSON, plus a skipped list (steps skipped for later)")
    parser.add_argument("--mark-step", action="append", default=[], metavar="STEP",
                        help="mark a setup step done (takes it off setup_later)")
    parser.add_argument("--later", action="append", default=[], metavar="STEP",
                        help="skip a setup step for now (counts as done, listed in setup_later)")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="set a value; dotted keys like crm.sheet_url; JSON values allowed")
    parser.add_argument("--next-step", action="store_true",
                        help="print the next setup step (lane-aware), or 'done' when every step is marked")
    parser.add_argument("--next", action="store_true", help="print the next setup turn as JSON")
    parser.add_argument("--new-conversation", action="store_true",
                        help="with --next: setup is picking up in a new conversation, so say_first welcomes "
                             "the agent back")
    parser.add_argument("--surface", choices=["cowork", "claude-code", "chat"], default=None,
                        help="with --next: where setup is running, if you know (default: best guess)")
    parser.add_argument("--my-preferences", action="store_true", help="show current preferences and how to change them")
    parser.add_argument("--infer-progress", action="store_true",
                        help="list the setup steps the files suggest are done, as proposed (marks nothing)")
    parser.add_argument("--confirm-inferred", action="append", default=[], metavar="STEP[,STEP]",
                        help="mark proposed steps done after the agent confirmed them")
    parser.add_argument("--create", action="store_true",
                        help="with --data-dir: save here even though it isn't an Insured OS folder yet "
                             "(only after the agent says this is their folder)")
    parser.add_argument("--resume", action="store_true",
                        help="print JSON: the next step, its plain name and minutes, and minutes left")
    parser.add_argument("--progress", action="store_true",
                        help="print JSON for the setup progress bar, with the one line to show")
    parser.add_argument("--progress-page", action="store_true",
                        help="write setup-progress.html in the data folder (a plain checklist page)")
    parser.add_argument("--check-value", action="append", default=[], metavar="KEY=VALUE",
                        help="check an answer for a placeholder (npn, license_number, phone, email, "
                             "mailing_address, zip); saves nothing")
    args = parser.parse_args(argv)

    if not (args.show or args.mark_step or args.later or args.set or args.next_step or args.next or args.my_preferences
            or args.infer_progress or args.resume or args.confirm_inferred or args.progress
            or args.progress_page or args.check_value):
        sys.stderr.write("Tell me what to do: --show, --mark-step, --later, --set, --next-step, "
                         "--infer-progress, --confirm-inferred, --resume, --progress, --progress-page "
                         "or --check-value.\n")
        return 2

    try:
        sets = [_parse_set(item) for item in args.set]
        for parts, _value in sets:
            _check_protected(parts)
        done_steps = [_check_step(s) for s in args.mark_step]
        later_steps = [_check_step(s) for s in args.later]
        confirmed = _split_steps(args.confirm_inferred)
        checks = [_parse_check(item) for item in args.check_value]
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    both = sorted(set(done_steps + confirmed) & set(later_steps))
    if both:
        sys.stderr.write("That didn't work: %s can't be done and skipped at once.\n" % ", ".join(both))
        return 2
    never = [s for s in confirmed if s in settings.NEVER_PROPOSED]
    if never:
        sys.stderr.write("That didn't work: %s is never worked out from files, so it can't be confirmed "
                         "that way. Mark it with --mark-step once the agent has really done it.\n"
                         % ", ".join(never))
        return 2

    only_checks = checks and not (args.show or done_steps or later_steps or sets or args.next_step or args.next or args.my_preferences
                                  or args.infer_progress or args.resume or confirmed or args.progress
                                  or args.progress_page)
    if only_checks:
        return _print_checks(checks)

    data_dir, problem = _find_folder(args.data_dir, create=args.create)
    if data_dir is None:
        sys.stderr.write(problem + "\n")
        return 1

    if "interview" in done_steps:
        try:
            lane_now = settings.setup_lane(settings.load(data_dir))
        except settings.SettingsError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
        lane_now = "one-job" if any(p == ["setup_lane"] and str(v).strip().lower() == "one-job" for p, v in sets) \
            else lane_now
        missing = settings.interview_missing(data_dir, lane_now)
        if missing:
            sys.stderr.write("That didn't work: your profile still needs %s, so the interview can't be marked "
                             "done yet. Ask for what's missing first (one plain question), or use --later "
                             "interview to come back to it.\n" % _join(missing))
            return 2
    if "system_check" in done_steps and not settings._doctor_ready(data_dir):
        sys.stderr.write("That didn't work: the system check doesn't say ready for this folder yet, so it can't "
                         "be marked done. Run the system check, fix what it lists, then mark it.\n")
        return 2
    if "compliance_profile" in done_steps and _profile_blank(data_dir):
        sys.stderr.write("That didn't work: your compliance profile is still blank (no states, texting provider or "
                         "registered number in rules/compliance-profile.md), so it can't be marked done. Go through "
                         "the compliance profile step first. Until then, --later compliance_profile or --set "
                         "compliance_mode=safest-defaults keeps the safest settings on.\n")
        return 2

    proposed = []
    page = None
    try:
        if args.infer_progress:
            proposed = settings.infer_progress(data_dir)["proposed"]
        if sets or done_steps or later_steps or confirmed:
            with settings.locked(data_dir):
                current = settings.load(data_dir)
                if sets:
                    for parts, value in sets:
                        if len(parts) == 1 and parts[0] in LANE_KEYS:
                            value = _normalise_lane_value(parts[0], value)
                        value = _normalise_backup_value(parts, value)
                        _apply_set(current, parts, value)
                    touched = {parts[0] for parts, _v in sets if len(parts) == 1 and parts[0] in LANE_KEYS}
                    problems = settings.check_lane_values({k: current[k] for k in touched})
                    problems += _backup_problems(current, sets)
                    if any(parts[0] == "routines" for parts, _v in sets):
                        problems += settings.check_routine_values(current)
                    if problems:
                        raise BadArgs(" ".join(problems))
                    if any(parts[0] in ("setup_lane", "first_job") for parts, _value in sets):
                        settings.set_one_job_steps(current)
                    settings.apply_safest_compliance(current)
                if confirmed:
                    # Worked out again from the files as they are now (and the settings above), so only a
                    # step the files really propose is marked.
                    unproven = settings.unproven_steps(data_dir, confirmed, current=current)
                    if unproven:
                        raise BadArgs("%s. Your files don't propose %s right now, so I changed nothing. Use "
                                      "--mark-step once it's really done."
                                      % ("; ".join(unproven.values()), ", ".join(unproven)))
                if sets:
                    settings.save(data_dir, current)
                for step in confirmed:
                    current = settings.mark_step(data_dir, step)
                for step in done_steps:
                    current = settings.mark_step(data_dir, step)
                for step in later_steps:
                    current = settings.mark_step(data_dir, step, later=True)
        else:
            # --show, --next-step, --resume and --progress only read: no lock, so nothing is
            # added to the folder. --progress-page writes only its own page, with no lock.
            current = settings.load(data_dir)
        if args.progress_page:
            page = settings.write_progress_page(data_dir, current)
        elif sets or done_steps or later_steps or confirmed:
            try:
                settings.refresh_progress_page(data_dir, current)
            except OSError as exc:
                sys.stderr.write("Your change is saved, but I couldn't update the setup checklist page (%s). "
                                 "Ask for the checklist page again to rebuild it.\n" % exc.__class__.__name__)
    except TimeoutError:
        sys.stderr.write("settings.json is busy: another Insured OS task is saving it. Try again in a moment.\n")
        return 1
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except settings.SettingsError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    except OSError as exc:
        what = "the setup progress page" if args.progress_page and page is None else "settings.json"
        sys.stderr.write("I couldn't save %s (%s). Check the folder isn't read-only.\n"
                         % (what, exc.__class__.__name__))
        return 1

    if args.show:
        print(json.dumps(show_view(current), indent=2, ensure_ascii=False))
    if args.next_step:
        nxt = settings.next_setup_step(current)
        print(nxt if nxt else "done")
    if args.next:
        print(json.dumps(settings.setup_next(current, new_conversation=args.new_conversation, surface=args.surface),
                         indent=2, ensure_ascii=False))
    if args.my_preferences:
        print("\n".join(_preferences(data_dir, current)))
    if args.resume:
        summary = settings.resume_summary(current)
        summary["proposed"] = proposed
        summary["inferred"] = {}
        summary["inferred_note"] = settings.INFER_NOTE
        summary["data_dir"] = str(data_dir)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    elif args.infer_progress and not (args.show or args.next_step or args.progress):
        print(json.dumps({"proposed": proposed, "inferred": {}, "note": settings.INFER_NOTE},
                         indent=2, ensure_ascii=False))
    if args.progress:
        print(json.dumps(settings.progress(current, data_dir=data_dir), indent=2, ensure_ascii=False))
    if page is not None:
        print(json.dumps({"page": str(page), "line": settings.progress(current)["line"]},
                         indent=2, ensure_ascii=False))
    if checks:
        _print_checks(checks)
    return 0


def _join(names) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


def _print_checks(checks) -> int:
    results = [settings.check_value(key, value) for key, value in checks]
    out = results[0] if len(results) == 1 else results
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _preferences(data_dir, current):
    from insured_os import records
    from insured_os.compliance import levels
    from ios_rules import ALWAYS_ON

    lines = ["How I check your messages"]
    for group in levels.describe(levels.load(data_dir)):
        lines.append(f"{group['name']} is {group['level']}. Say 'change my {group['name'].lower()} check'.")
    lines.extend(f"Always on. {rule}" for rule in ALWAYS_ON)
    lines.append("\nHow I work with you")
    profile = records.read_agent_profile(data_dir)
    for key, label, ask in (
        ("ai_mode", "Working style", "change how you work with me"),
        ("answer_length", "Answer length", "make your answers shorter"),
        ("explain_level", "Explanation detail", "change how much you explain"),
        ("check_in", "Check-in style", "change when you check in"),
    ):
        lines.append(f"{label} is {profile.get(key) or 'the default'}. Say '{ask}'.")
    lines.append("\nReminders")
    for key, label in (("setup_nudges", "Setup reminders"), ("voice_tune_up_offers", "Voice tune-up offers"),
                       ("checkins_offer", "30- and 90-day check-ins"), ("backup_reminders", "Backup reminders")):
        level = "on" if settings.preference_on(current, key) else "off"
        lines.append(f"{label} are {level}. Say 'turn {label.lower()} on or off'.")
    lines.append("\nTools")
    crm = current.get("crm") or {}
    lines.append(f"CRM is {crm.get('type') or 'not set'}. Say 'change my CRM'.")
    connected = [label for key, label in (("calendar", "calendar"), ("email", "email"), ("texting", "texting"),
                                          ("notes", "notes"), ("social", "social posting"))
                 if current.get(key) and current.get(key) != "none"]
    lines.append(f"Tools on file include {', '.join(connected) or 'none'}. Say 'change my connected tools'.")
    checked = [str(name) for name in current.get("client_message_tools") or []]
    lines.append(f"Team tools checked for sends are {', '.join(checked) or 'none'}. Say 'check my client messages in Slack'.")
    lines.append("\nAutomatic steps")
    level = "on" if settings.preference_on(current, "voice_edit_logging") else "off"
    lines.append(f"Learning from your edits is {level}. Say 'turn voice edit logging on or off'.")
    return lines


if __name__ == "__main__":
    sys.exit(main())
