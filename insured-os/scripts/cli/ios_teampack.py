"""Make or bring in a team starter pack: an agency owner's rules for their agents (decision D30).

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_teampack.py export  --data-dir "<owner folder>"
    scripts/run scripts/cli/ios_teampack.py preview --data-dir "<agent folder>" --file "<team-pack.json>"
    scripts/run scripts/cli/ios_teampack.py import  --data-dir "<agent folder>" --file "<team-pack.json>" --yes
    scripts/run scripts/cli/ios_teampack.py import  --data-dir "<agent folder>" --file "<team-pack.json>" --yes \
        --wording-date CW-2026-01=2026-11-20

export   reads only rules/compliance-profile.md (the settings that make the check stricter and the
         lines under its "## " sections), rules/approved-templates.md, rules/consent-wording.md,
         agent/disclaimers.md, and agent/profile.md and agent/licenses.md for the agency name and the
         owner's own details (to keep them out). Never people, clients, leads, logs, drafts, skill
         state, licenses or voice. A row that names a client or lead, or holds their phone or email,
         is left out and listed in "left_out".
         The owner's own name, NPN, license numbers, phone and email are taken out: a sentence with
         them is cut from a disclaimer or a profile line (the agency-level sentences stay; each cut is
         listed in "stripped"), and a template or consent wording with them is left out.
         The compliance settings go in only when the owner's own compliance profile is finished (done
         for real, not skipped or the safest settings), and only the ones filled in; otherwise
         "settings_exported" is false and "settings_note" says why. Texting registration never goes in
         (it belongs to a phone number).
         --out is optional: the default is <owner folder>/exports/team-pack.json. A pack is never
         saved in the team/ folder (that's one file per downline agent) or inside the plugin.
preview  shows what an import would change, with the words of every template, consent wording and
         disclaimer it would add, and changes nothing.
import   without --yes, the same as preview. With --yes, it merges:
           - approved templates are NEVER approved for the agent. They go under "From your team, needs
             your okay" in rules/approved-templates.md, outside the table the compliance check reads,
             so none sends on its own until the agent reads it and approves it.
           - consent wording is added by id only when the agent's records (households, leads, the
             consent log, crm/*.csv) don't cite that id and their list doesn't have it. A wording whose
             id the records cite, or that their list has with other words, is held ("held", with a
             "suggested_id"); once the agent confirms the date they started using it,
             --wording-date <pack id>=<date> adds it under the suggested new free id with that date. A
             new row never makes an older consent count.
           - disclaimers the agent doesn't have yet are added by id (a sentence with an NPN or license
             number is cut on the way in). An id the agent already has with different text is a
             clash: listed, never overwritten.
           - compliance settings, stricter wins: states_called_into and carrier_ad_preapproval become
             the union; quiet_hours_override becomes the narrower window (two windows that don't
             overlap are a clash, the agent's kept); the pack's upline_social_rules are added to the
             agent's own. While the agent's own compliance step is open, the agency's states wait (a
             note in the profile, "held" in the output), so the safest settings stay on.
             a2p_10dlc_registered is never changed: a difference is a note.
           - lines under the compliance profile's "## " sections that the agent doesn't have are added.
         The agent's own licenses, voice, profile, rules/states.md, texting_provider and texting
         registration are never touched, and neither are compliance_mode, setup_later or
         setup_progress: importing never finishes the compliance step. Each file is saved whole and
         safely (no lock file). The import is recorded in settings.json as team_pack: {"from_agency",
         "imported", "file"}.

JSON (always printed):
  export:  {"ok", "mode": "export", "out", "agency_name", "counts": {"approved_templates",
            "consent_wording", "disclaimers", "settings", "section_lines"}, "left_out": [{"file", "item",
            "why"}], "stripped": [{"file", "item", "removed", "why"}], "settings_exported",
            "settings_note", "message"}
  preview / import:
           {"ok", "mode": "preview" | "import", "applied": bool, "agency_name",
            "compliance_settings": {"changes": [{"key", "from", "to", "why"}], "notes": [{"key", "yours",
              "pack", "why"}], "held": {"states_called_into": [...]}, "kept": [keys]},
            "compliance_step_open": bool,
            "profile_lines_added": [{"section", "line"}],
            "approved_templates": {"add": [ids], "same": [ids], "rows": [{"id", "channel", "purpose",
              "text"}], "needs_okay": true},
            "consent_wording": {"add": [ids], "same": [ids], "held": [{"id", "suggested_id", "text", "date",
              "used_on", "why", "cited_by"}], "added_as": [{"pack_id", "id", "date"}], "rows": [{"id",
              "date", "used_on", "text"}]},
            "disclaimers": {"add": [names], "same": [names], "rows": [{"id", "where_it_goes", "text"}]},
            "clashes": [{"file", "id" or "key", "yours", "pack", "why"}],
            "stripped": [{"file", "item", "removed", "why"}],
            "warnings": [{"file", "id", "why"}]: a template or consent wording that names the exporting
              owner (worked out from the pack's words, like "Taylor Brooks of <agency>", and the agent's
              upline), or a template naming the owner's business when the agent's profile has another
              business or none. They still come in, templates still under "needs your okay", and the
              row carries the same "warning",
            "files_changed": [paths], "untouched": [paths], "settings_key": "team_pack",
            "team_pack": {"from_agency", "imported", "file"} (after --yes), "message"}

Exit codes: 0 done, 1 something to fix (no folder, a file can't be read, a bad pack, a --wording-date
that doesn't fit), 2 bad arguments.
"""

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths, records, settings, teampack  # noqa: E402

SETTINGS_KEY = "team_pack"


class BadArgs(Exception):
    """Arguments that can't be used. The message is plain words."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _folder(arg) -> Path:
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise teampack.PackProblem("There's no folder at %s." % target)
        if not paths.looks_like_data_folder(target):
            raise teampack.PackProblem("%s isn't an Insured OS folder (no Insured OS settings.json), so I didn't "
                                       "touch it. Check the folder and try again." % target)
        return target.resolve()
    found = paths.find_data_folder()
    if found is None:
        raise teampack.PackProblem(paths.missing_folder_message() or "I can't find your Insured OS folder.")
    return Path(found).resolve()


def _today(arg):
    if not arg:
        return date.today()
    try:
        return date.fromisoformat(arg.strip())
    except ValueError:
        raise BadArgs("--today needs a date like 2026-11-16.")


DEFAULT_PACK = Path("exports") / "team-pack.json"


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except (ValueError, OSError):
        return False


def _plural(n, word, many=None):
    return "%d %s" % (n, word if n == 1 else (many or word + "s"))


# Said word for word in the owner's read-back (skills/setup/references/team-pack.md): how the pack gets to the
# agents, what each agent does with it, and that their own licenses and voice stay theirs to enter.
SHARE_LINE = ("Send the pack file to each agent (email or a shared Drive folder). When they set up Insured OS, they "
              "say 'I have a team pack' and attach it. Each agent still enters their own licenses and voice: the "
              "pack never holds them.")


def run_export(args):
    data_dir = _folder(args.data_dir)
    out_path = Path(args.out).expanduser() if args.out else data_dir / DEFAULT_PACK
    if paths.is_inside_plugin(out_path):
        raise teampack.PackProblem("I won't write inside the plugin folder. Save the pack in the data folder or "
                                   "somewhere the agents can reach.")
    if _inside(out_path, data_dir / "team"):
        raise teampack.PackProblem("The team folder holds one file per downline agent, so the pack doesn't go "
                                   "there. Leave out --out to save it as %s." % (data_dir / DEFAULT_PACK))
    if out_path.exists() and not out_path.is_file():
        raise teampack.PackProblem("There's a folder at %s, not a file." % out_path)
    report = {}
    pack, left_out = teampack.export_pack(data_dir, today=_today(args.today), report=report)
    paths.write_text_safely(out_path, json.dumps(pack, indent=2, ensure_ascii=False) + "\n")
    cp = pack["compliance_profile"]
    counts = {"approved_templates": len(pack["approved_templates"]), "consent_wording": len(pack["consent_wording"]),
              "disclaimers": len(pack["disclaimers"]), "settings": len(cp["settings"]),
              "section_lines": sum(len(v) for v in cp["sections"].values())}
    msg = ("Saved the team pack for %s to %s: %s, %s, %s%s. No people, clients, leads or logs are in it."
           % (pack["agency_name"] or "your agency", out_path,
              _plural(counts["approved_templates"], "approved template"),
              _plural(counts["consent_wording"], "consent wording"),
              _plural(counts["disclaimers"], "disclaimer"),
              " and your compliance settings" if counts["settings"] else ""))
    if report.get("settings_note"):
        msg += " " + report["settings_note"]
    if not pack["agency_name"]:
        msg += " Your agency name is blank in agent/profile.md; add it so agents can see who the pack is from."
    stripped = report.get("stripped") or []
    if stripped:
        msg += (" Took out your own details, since each agent uses their own: %s."
                % "; ".join('"%s" from %s in %s (%s)' % (x["removed"], x["item"], x["file"], x["why"].split(";")[0])
                            for x in stripped))
    other = [x for x in left_out if x["item"] != "compliance settings"]
    if other:
        msg += (" Left out %s: %s." % (_plural(len(other), "item"),
                                       "; ".join("%s in %s (%s)" % (x["item"], x["file"], x["why"]) for x in other)))
    return {"ok": True, "mode": "export", "out": str(out_path), "agency_name": pack["agency_name"],
            "counts": counts, "left_out": left_out, "stripped": stripped,
            "settings_exported": bool(report.get("settings_exported")),
            "settings_note": report.get("settings_note") or "", "message": msg, "share_line": SHARE_LINE}


def _end(text):
    """One full stop at the end, even after a quoted sentence that has its own."""
    return text if text.endswith(('."', '!"', '?"')) else text + "."


def _plan_words(plan, applied):
    bits = []
    verb = "Added" if applied else "Would add"
    tpl = plan["approved_templates"]["rows"]
    if tpl:
        bits.append("%s from your team that need your okay before any can send on its own (they're not approved "
                    "yet): %s" % (_plural(len(tpl), "template"),
                                  "; ".join('%s (%s): "%s"' % (r["id"], r["channel"] or "any channel", r["text"])
                                            for r in tpl)))
    cw = plan["consent_wording"]["rows"]
    if cw:
        bits.append("%s, which only counts for people who agree through it from its date on: %s"
                    % (_plural(len(cw), "consent wording"),
                       "; ".join('%s, from %s, on %s: "%s"' % (r["id"], r["date"] or "no date", r["used_on"] or
                                                               "no place given", r["text"]) for r in cw)))
    dis = plan["disclaimers"]["rows"]
    if dis:
        bits.append("%s: %s" % (_plural(len(dis), "disclaimer"),
                                "; ".join('%s (%s): "%s"' % (r["id"], r["where_it_goes"] or "anywhere", r["text"])
                                          for r in dis)))
    for c in plan["compliance_settings"]["changes"]:
        bits.append("%s: %s, because %s" % (c["key"], json.dumps(c["to"]), c["why"]))
    if plan["profile_lines_added"]:
        bits.append("%s in your compliance profile" % _plural(len(plan["profile_lines_added"]), "line"))
    who = plan["agency_name"] or "the agency"
    if bits:
        msg = _end("%s from %s's pack: %s" % (verb, who, "; ".join(bits)))
    else:
        msg = "Nothing new in %s's pack: you already have all of it." % who
    if plan["consent_wording"]["added_as"]:
        msg += " Added under new ids: %s." % "; ".join(
            "the agency's %s as %s, from %s" % (x["pack_id"], x["id"], x["date"])
            for x in plan["consent_wording"]["added_as"])
    msg += " A new consent wording never makes an older consent count."
    for n in plan["compliance_settings"]["notes"]:
        msg += " %s." % (n["why"][:1].upper() + n["why"][1:])
    held = plan["consent_wording"]["held"]
    if held:
        msg += (" Held back %s: %s If the agent uses the agency's wording on their own forms, ask the date they "
                "started, then run import again with --wording-date <id>=<date> to add it under a new id."
                % (_plural(len(held), "consent wording"),
                   _end("; ".join('%s (%s; it would go in as %s): "%s"' % (h["id"], h["why"], h["suggested_id"],
                                                                          h["text"]) for h in held))))
    other = [c for c in plan["clashes"] if c.get("file") != teampack.WORDING]
    if other:
        msg += " %d clash%s, kept yours: %s." % (len(other), "" if len(other) == 1 else "es",
                                                  "; ".join("%s %s (%s)" % (c["file"], c.get("id") or c.get("key"),
                                                                            c["why"]) for c in other))
    warnings = plan.get("warnings") or []
    if warnings:
        msg += " Read %s before you use %s: %s." % (
            "this one" if len(warnings) == 1 else "these %d" % len(warnings), "it" if len(warnings) == 1 else "them",
            "; ".join("%s in %s (%s)" % (w["id"], w["file"], w["why"]) for w in warnings))
    if plan["stripped"]:
        msg += " Left out of the pack's words: %s." % "; ".join(
            '"%s" from %s (%s)' % (x["removed"], x["item"], x["why"]) for x in plan["stripped"])
    if plan.get("compliance_step_open") and not plan["compliance_settings"]["held"]:
        msg += (" Your compliance step is still open, so the safest settings stay on until you go through it; "
                "the pack doesn't finish it.")
    msg += " Your licenses, voice, profile and texting registration weren't touched."
    if not applied and plan["files"]:
        msg += " Nothing is changed yet: run import with --yes once the agent says go."
    return msg


def _wording_dates(items, today):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise BadArgs("--wording-date needs ID=DATE, for example CW-2026-01=2026-11-20.")
        rid, raw = item.split("=", 1)
        rid = rid.strip()
        try:
            when = date.fromisoformat(raw.strip())
        except ValueError:
            raise BadArgs("--wording-date needs a date like 2026-11-20 after the =.")
        if not rid:
            raise BadArgs("--wording-date needs the pack's wording id before the =.")
        out[rid] = when
    return out


def run_merge(args, mode):
    if not args.file:
        raise BadArgs("%s needs --file, the team pack the agency owner sent." % mode)
    today = _today(args.today)
    dates = _wording_dates(args.wording_date, today)
    data_dir = _folder(args.data_dir)
    pack = teampack.read_pack(args.file)
    plan = teampack.plan_import(data_dir, pack, wording_dates=dates, today=today)
    apply = mode == "import" and args.yes
    out = {"ok": True, "mode": mode, "applied": False, "agency_name": plan["agency_name"],
           "compliance_settings": plan["compliance_settings"], "compliance_step_open": plan["compliance_step_open"],
           "profile_lines_added": plan["profile_lines_added"],
           "approved_templates": plan["approved_templates"], "consent_wording": plan["consent_wording"],
           "disclaimers": plan["disclaimers"], "clashes": plan["clashes"], "stripped": plan["stripped"],
           "warnings": plan.get("warnings") or [],
           "files_changed": sorted(plan["files"]), "untouched": plan["untouched"], "settings_key": SETTINGS_KEY}
    if apply:
        written = teampack.apply_plan(data_dir, plan, use_rule_levels=args.use_rule_levels)
        record = {"from_agency": plan["agency_name"], "imported": today.isoformat(),
                  "file": Path(args.file).name}
        try:
            # Only the record of the import: compliance_mode, setup_later and setup_progress stay as they are.
            settings.update(data_dir, {SETTINGS_KEY: record})
            out["team_pack"] = record
        except (settings.SettingsError, OSError, TimeoutError) as exc:
            out["team_pack"] = record
            out["settings_error"] = ("The rules are in, but I couldn't note the import in settings.json (%s). Run "
                                     "ios_settings.py --set team_pack.from_agency=\"%s\" when you can."
                                     % (exc.__class__.__name__, plan["agency_name"]))
        out["applied"] = True
        out["files_changed"] = written
    out["message"] = _plan_words(plan, apply)
    if "rule_offer" in plan:
        out["rule_levels_applied"] = apply and args.use_rule_levels
        if not apply:
            out["rule_offer"] = plan["rule_offer"]
        elif out["rule_levels_applied"]:
            out["message"] += " I used the agency's check levels with your okay."
        else:
            out["message"] += " I kept your check levels."
    return out


def main(argv=None) -> int:
    parser = _Parser(description="Export or import a team starter pack (an agency owner's rules).")
    parser.add_argument("action", choices=["export", "preview", "import"])
    parser.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--out", help="export: where to save the pack (default: exports/team-pack.json in the "
                                      "owner's folder)")
    parser.add_argument("--file", help="preview / import: the pack")
    parser.add_argument("--yes", action="store_true", help="import: the agent said go, so write the changes")
    parser.add_argument("--use-rule-levels", action="store_true",
                        help="import with --yes after the agent separately accepts the agency's check levels")
    parser.add_argument("--wording-date", action="append", default=[], metavar="ID=DATE",
                        help="import: add a held-back consent wording under a new id, from the date the agent "
                             "confirmed they started using it")
    parser.add_argument("--today", help="the date to treat as today (2026-11-16), for tests")
    parser.add_argument("--json", action="store_true", help="print JSON (always on)")
    args = parser.parse_args(argv)
    try:
        if args.use_rule_levels and (args.action != "import" or not args.yes):
            raise BadArgs("Use --use-rule-levels with import --yes after the agent accepts the offered levels.")
        out = run_export(args) if args.action == "export" else run_merge(args, args.action)
    except BadArgs as exc:
        sys.stderr.write("That didn't work: %s\n" % exc)
        return 2
    except teampack.PackProblem as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False))
        return 1
    except records.UnreadableFileError as exc:
        print(json.dumps({"ok": False, "error": "%s %s" % (exc.reason, exc.fix)}, indent=2, ensure_ascii=False))
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "error": "I couldn't save a file (%s). Check the folder isn't read-only and "
                                                "nothing has the file open, then try again."
                                                % exc.__class__.__name__}, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _quiet_main() -> int:
    try:
        code = main()
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        return 0


if __name__ == "__main__":
    sys.exit(_quiet_main())
