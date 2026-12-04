"""Create or check the agent's Insured OS data folder.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_init.py --path "<folder>" --mode solo --write-pointer
    scripts/run scripts/cli/ios_init.py --check --json
    scripts/run scripts/cli/ios_init.py --suggest --surface cowork --json
--data-dir works the same as --path, so one flag works for every script.

Outside Cowork, --suggest proposes a folder called "Insured OS" on the
agent's real Desktop first (D45; on Windows that's often inside OneDrive),
when the computer has a Desktop, then the other usual spots (Google Drive,
the home folder). "choices" lists them in that order. Any other place the
agent picks works too. Paths can hold spaces, so always quote them.

In Cowork, --suggest only ever suggests a connected folder. With none
connected it returns "suggested": null and a plain message asking the agent
to connect one first. With more than one Insured OS folder connected it also
returns "suggested": null, lists them in "candidates", and asks which one. Creating a folder in the Cowork workspace's own space
(its home folder, outside the connected folders) is refused, because that
space is wiped after each session.

More than one Insured OS folder connected (Cowork): ask the agent which one
is theirs, then
    scripts/run scripts/cli/ios_init.py --path "<that folder>" --remember
saves the pointer to it and changes nothing else. In Cowork that lasts for
the session, and the safety hooks use it too.

Exit codes: 0 done (or check found nothing wrong), 1 something needs
fixing or failed, 2 bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import data_folder, paths, settings  # noqa: E402


def _print(obj, as_json: bool, lines) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)


def _suggest(as_json: bool, surface=None) -> int:
    info = paths.explain_data_folder()
    if info["source"] == paths.SOURCE_DEFAULT and not paths.is_cowork(surface):
        desk = data_folder.desktop_data_folder()
        if paths.has_marker(desk):
            # The finder's Desktop step (D45): an Insured OS folder there is the current one.
            info = dict(info, path=str(desk), source="desktop", exists=True,
                        message="Using the Insured OS folder on your Desktop.")
    # One detection for every script (paths.detect_surface), so this and the
    # system check (ios_doctor.py) always name the same surface.
    detected = paths.detect_surface(surface)
    cowork = detected == paths.SURFACE_COWORK
    # In Cowork the workspace can't see Google Drive on the agent's computer,
    # and a Drive-looking folder in the workspace's own space isn't theirs.
    drive = None if cowork else paths.guess_google_drive_folder()
    suggestion = paths.suggest_data_folder_info(surface)
    if info["source"] in paths.MANY_SOURCES:
        # More than one Insured OS folder is connected. Never name one: the
        # agent says which, because the wrong folder could miss an opt-out.
        suggestion = {"path": None, "message": info["message"] if info["source"] == paths.SOURCE_LOCAL_MANY else paths.COWORK_MANY_FOUND}
    choices = [] if cowork else _choices(suggestion)
    if choices and info["source"] not in paths.MANY_SOURCES:
        suggestion = {"path": choices[0]["path"], "message": choices[0]["why"]}
    suggested = suggestion["path"]
    connected = paths.connected_folders()
    obj = {
        "surface": detected,
        "current": info["path"],
        "current_source": info["source"],
        "current_exists": info["exists"],
        "candidates": info["candidates"],
        "message": info["message"],
        "google_drive": str(drive) if drive else None,
        "connected_folders": [str(c) for c in connected],
        "suggested": suggested,
        "suggestion_message": suggestion["message"],
        "desktop": None if cowork else str(data_folder.desktop_dir()),
        "choices": choices,
        "pointer_file": str(paths.pointer_file()),
    }
    if cowork and info["source"] == paths.SOURCE_DEFAULT:
        # The default home spot isn't a real option in Cowork; don't offer it as "current".
        obj["current"] = None
        obj["current_exists"] = False
        obj["message"] = "No Insured OS folder is connected to Cowork yet."
    if info["source"] == paths.SOURCE_SETTINGS_DAMAGED:
        obj["settings_damaged"] = True
        obj["repair_command"] = "ios_init.py --path \"%s\" --repair-settings" % info["path"]
        lines = [info["message"]]
    elif info["source"] in paths.MANY_SOURCES:
        lines = [info["message"]] + ["  %s" % c for c in info["candidates"]]
    elif obj["current"]:
        lines = ["Insured OS folder right now: %s (%s)" % (
            info["path"], "exists" if info["exists"] else "not created yet")]
    else:
        lines = [obj["message"]]
    if cowork:
        lines.append("Google Drive folder: can't see it from Cowork. Check it on your own computer.")
    else:
        lines.append("Google Drive folder: %s" % (drive if drive else "not found on this computer"))
    if connected:
        lines.append("Connected folders: %s" % ", ".join(str(c) for c in connected))
    if suggested:
        lines.append("Suggested spot for a new folder: %s" % suggested)
    if len(choices) > 1:
        lines.append("Other spots that work: %s" % "; ".join(c["path"] for c in choices[1:]))
    if info["source"] not in paths.MANY_SOURCES:
        lines.append(suggestion["message"])  # the "more than one" words are already first
    _print(obj, as_json, lines)
    return 0


def _choices(fallback) -> list:
    """Where a new folder could go outside Claude's desktop app workspace, best first (D45). Shared with the
    system check: data_folder.folder_choices."""
    return data_folder.folder_choices(fallback)


def _check(target: Path, as_json: bool) -> int:
    report = data_folder.check(target)
    lines = ["Checked %s" % report["data_dir"]]
    if report["ok"]:
        lines.append("Everything's in place.")
    else:
        for m in report["missing"]:
            lines.append("Missing: %s" % m)
        for p in report["problems"]:
            lines.append("Needs a look: %s" % p)
        for f in report.get("fixes") or []:
            lines.append("What to do: %s" % f)
        if report["missing"]:
            lines.append("Running setup again fills in anything missing without touching your files.")
    _print(report, as_json, lines)
    return 0 if report["ok"] else 1


def _repair_settings(target: Path, mode: str) -> str:
    """Keep the damaged settings.json as settings.json.damaged (overwritten,
    never deleted, so this works where Cowork blocks deletes). Then put back
    the copy the last in-place save kept (.settings.json.bak) when it reads
    fine, else fresh default settings. Returns "backup" or "defaults"."""
    sp = settings.settings_path(target)
    paths.write_text_safely(target / "settings.json.damaged", sp.read_bytes().decode("utf-8", "replace"))
    backup = paths.backup_path(sp)
    try:
        saved = json.loads(backup.read_text(encoding="utf-8-sig")) if backup.is_file() else None
    except (OSError, ValueError):
        saved = None
    if isinstance(saved, dict) and (settings.MARKER_KEY in saved or "data_version" in saved):
        settings.save(target, saved)  # the copy kept by the last in-place save: nothing is lost
        return "backup"
    settings.save(target, settings.default_settings(mode=mode))
    return "defaults"


def _create(target: Path, mode: str, write_pointer: bool, local_crm: bool, as_json: bool,
            surface=None, repaired: str = "") -> int:
    if paths.in_cowork_own_space(target, surface):
        suggestion = paths.suggest_data_folder_info(surface)
        msg = ("I won't make your Insured OS folder at %s. That's Cowork's own space, and it's "
               "wiped after each session, so your clients and opt-outs would be lost. "
               "Use a folder you connected to Cowork." % target)
        obj = {"error": msg, "data_dir": str(target), "suggested": suggestion["path"],
               "suggestion_message": suggestion["message"]}
        _print(obj, as_json, [msg, suggestion["message"]])
        return 1
    try:
        report = data_folder.create(target, mode=mode, write_pointer=write_pointer)
    except (ValueError, OSError) as exc:
        obj = {"error": str(exc), "data_dir": str(target)}
        _print(obj, as_json, ["Couldn't create the folder: %s" % exc])
        return 1
    if local_crm:
        try:
            current = settings.load(target)
        except settings.SettingsError:
            current = settings.default_settings(mode=mode)
        crm_report = data_folder.create_local_crm(target, addons=current.get("addons") or [])
        report["created"].extend(crm_report["created"])
        report["kept"].extend(crm_report["kept"])
    lines = ["Insured OS folder: %s" % report["data_dir"]]
    if repaired == "backup":
        report["repaired_settings"] = "backup"
        lines.append("Your settings.json was damaged, so I kept it as settings.json.damaged and put back the copy "
                     "saved just before. Your clients and logs weren't touched.")
    elif repaired:
        report["repaired_settings"] = "defaults"
        lines.append("Your settings.json was damaged, so I kept it as settings.json.damaged and wrote fresh "
                     "settings. Setup will ask its steps again. Your clients and logs weren't touched.")
    new_items = [c for c in report["created"] if c != "./"]
    lines.append("Made %d new item(s), kept %d that were already there." % (len(new_items), len(report["kept"])))
    if report.get("marked"):
        lines.append("Your settings.json is from an older version, so I added the Insured OS marker to it "
                     "(nothing else changed). Every script recognizes this folder now.")
    if report["pointer"]:
        lines.append("Saved the pointer so Insured OS can always find this folder.")
    if not report["findable"]:
        lines.append("Heads up: Insured OS won't find this folder on its own. Run again with --write-pointer.")
    _print(report, as_json, lines)
    return 0


def _remember(target: Path, as_json: bool) -> int:
    """Save the pointer to an Insured OS folder that already exists, and
    change nothing else. In Cowork the pointer lives in the session's own
    home, so it lasts for this session: the agent's answer to "which of
    these folders is yours?" then reaches the safety hooks too."""
    if not paths.looks_like_data_folder(target):
        msg = ("%s isn't an Insured OS folder (no Insured OS settings.json and logs folder), so I "
               "didn't point at it." % target)
        _print({"error": msg, "data_dir": str(target)}, as_json, [msg])
        return 1
    try:
        pointer = paths.write_pointer(target)
    except OSError as exc:
        msg = "I couldn't save the pointer (%s)." % exc.__class__.__name__
        _print({"error": msg, "data_dir": str(target)}, as_json, [msg])
        return 1
    found = paths.find_data_folder()
    obj = {"data_dir": str(target.resolve()), "pointer": str(pointer),
           "findable": found is not None and found.resolve() == target.resolve()}
    _print(obj, as_json, ["Got it. I'll use %s from now on%s." % (
        target, " in this session" if paths.is_cowork() else "")])
    return 0 if obj["findable"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Create or check the Insured OS data folder.")
    parser.add_argument("--path", "--data-dir", dest="path",
                        help="the data folder (default: the one Insured OS already uses, else Desktop/Insured OS when "
                             "that's already an Insured OS folder, else ~/insured-os-data). "
                             "--data-dir is the same thing")
    parser.add_argument("--mode", choices=settings.MODES, default="solo", help="solo, owner or team (default solo)")
    parser.add_argument("--write-pointer", action="store_true", help="save the pointer file so scripts can find the folder")
    parser.add_argument("--check", action="store_true", help="only report what's missing; change nothing")
    parser.add_argument("--local-crm", action="store_true", help="also make the fallback CSV CRM in crm/")
    parser.add_argument("--suggest", action="store_true", help="show where the folder is now and where a new one should go")
    parser.add_argument("--surface", choices=["cowork", "claude-code", "chat"], default=None,
                        help="where Insured OS is running, if you know (default: best guess)")
    parser.add_argument("--remember", action="store_true",
                        help="with --path: point Insured OS at this existing Insured OS folder and change "
                             "nothing else (use it when more than one folder is connected)")
    parser.add_argument("--repair-settings", action="store_true",
                        help="with --path: replace a damaged settings.json with fresh settings (the damaged one is "
                             "kept as settings.json.damaged). Only after the agent says yes")
    parser.add_argument("--json", action="store_true", help="print JSON instead of plain lines")
    args = parser.parse_args(argv)

    if args.suggest:
        return _suggest(args.json, args.surface)
    if args.remember:
        if not args.path:
            sys.stderr.write("--remember needs --path with the folder to use.\n")
            return 2
        return _remember(Path(args.path).expanduser(), args.json)

    if args.path:
        target = Path(args.path).expanduser()
    else:
        target, source = paths.resolve_data_folder()
        if source == paths.SOURCE_DEFAULT and not paths.is_cowork(args.surface):
            # Desktop/Insured OS (D45) comes before the old home-folder spot,
            # but only when it's already an Insured OS folder.
            desk = data_folder.desktop_data_folder()
            if paths.has_marker(desk) or paths.settings_damaged(desk):
                target = desk
        if source in paths.MANY_SOURCES:
            info = paths.explain_data_folder()
            _print({"error": info["message"], "candidates": info["candidates"]}, args.json,
                   [info["message"]] + ["  %s" % c for c in info["candidates"]] +
                   ["Run again with --path and the folder you want."])
            return 1
        if source == paths.SOURCE_SETTINGS_DAMAGED and not args.repair_settings and not args.check:
            info = paths.explain_data_folder()
            msg = info["message"]
            _print({"error": msg, "data_dir": str(target), "settings_damaged": True}, args.json,
                   [msg, "Run again with --path \"%s\" --repair-settings once the agent says yes." % target])
            return 1
        if source == paths.SOURCE_POINTER_BROKEN:
            msg = paths.POINTER_BROKEN
            _print({"error": msg, "pointer_file": str(paths.pointer_file())}, args.json,
                   [msg, "Run again with --path and your folder, plus --write-pointer, to fix it."])
            return 1

    if args.check:
        return _check(target, args.json)
    if paths.settings_damaged(target):
        if not args.repair_settings:
            msg = ("The settings.json in %s is damaged, so Insured OS can't recognise this folder and holds every "
                   "send. Your clients and logs are fine. Ask the agent, then run this again with "
                   "--repair-settings: I'll keep the damaged file as settings.json.damaged and write fresh "
                   "settings (setup asks its steps again; nothing else changes)." % target)
            _print({"error": msg, "data_dir": str(target), "settings_damaged": True}, args.json, [msg])
            return 1
        try:
            repaired = _repair_settings(target, args.mode)
        except OSError as exc:
            msg = "I couldn't repair settings.json (%s). Close it in any program that has it open and try again." % (
                exc.__class__.__name__)
            _print({"error": msg, "data_dir": str(target)}, args.json, [msg])
            return 1
    else:
        repaired = ""
    return _create(target, args.mode, args.write_pointer, args.local_crm, args.json, args.surface,
                   repaired=repaired)


if __name__ == "__main__":
    sys.exit(main())
