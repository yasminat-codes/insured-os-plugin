"""Back up the agent's Insured OS data folder (D46).

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_backup.py detect --data-dir "<folder>"
    scripts/run scripts/cli/ios_backup.py run --data-dir "<folder>" --to "<backup folder>" --keep 8
    scripts/run scripts/cli/ios_backup.py status --data-dir "<folder>" --json
Paths often hold spaces (Desktop/Insured OS), so always quote them.

detect  says which sync app already covers the folder (onedrive, icloud,
        google-drive, dropbox) or none, worked out from the folder's real
        path only. It never reads an account file. "none" with "couldn't
        tell" means we couldn't be sure, not that nothing syncs it.
        JSON "hint" is "icloud-desktop-maybe" when the folder is on a Mac's
        Desktop or in Documents and iCloud may or may not sync those (ask
        the agent once). JSON "available" lists the sync app folders on this
        computer as [{provider, folder}]. JSON "os" is mac, windows, linux
        or unknown (unknown in Claude's desktop app workspace), "recommended"
        is {provider, sentence}: where the folder should live and why, in one
        line (Mac iCloud, Windows OneDrive, another sync app already there,
        or "plugin" for dated copies), and "snapshot_target" is an "Insured
        OS Backups" folder beside the data folder inside the same sync app
        (blank when the folder isn't synced). The
        folder doesn't have to be an Insured OS folder yet. It saves
        nothing: setup records the agent's choice with
            ios_settings.py --set backup.method=sync --set backup.provider=onedrive
run     zips the whole folder to --to (a folder the agent picked, like a USB
        drive), as insured-os-backup-YYYY-MM-DD-HHMMSS.zip, and keeps the
        newest --keep (default: backup.keep in settings.json, else the
        frequency's default: twice-daily and daily 14, every-3-days 10,
        weekly 8, none chosen 8). --if-due skips quietly (JSON "skipped":
        true, "reason": "not_due", exit 0) while the last copy is younger
        than the frequency allows (twice-daily 10 hours, daily 20,
        every-3-days 68, weekly 164). JSON "same_drive" is true, with a plain
        "warning", when the copy is on the same drive as the folder and
        outside any sync app. Only
        older zips named like that, in --to, are ever removed. Without --to
        it uses backup.target from settings.json. Refuses a --to inside the
        data folder or inside the plugin, and refuses (plain words, nothing
        written) when --to hasn't room for the folder plus a margin. Says
        the folder's size (JSON: folder_bytes, free_bytes). Saves
        backup.target and backup.last_run; sets backup.method=plugin only
        when it's blank or none, or with --set-method (JSON: method_set), so
        a one-off backup never overrides "sync".
status  method, provider, frequency, target, last run and whether the dated
        copies are stale (older than twice the chosen interval: twice-daily
        1 day, daily 2, every-3-days 6, weekly 14, none chosen 14; or never
        made), with one plain sentence.

--data-dir is optional: without it Insured OS finds the folder the usual way.
--now takes an ISO date and time (for tests and scheduled runs).
--json prints JSON instead of plain sentences.

Exit codes: 0 done, 1 something stopped it (plain words say what),
2 a bad command.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import backup, data_folder, paths, settings  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


def _print(obj, as_json: bool, lines) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)


def _problem(msg: str, as_json: bool, code: int = 1) -> int:
    _print({"error": msg}, as_json, [msg])
    return code


def _find_folder(arg, must_be_ours: bool):
    """(folder, "") or (None, plain words)."""
    if arg:
        target = Path(arg).expanduser()
        if must_be_ours and not paths.looks_like_data_folder(target):
            return None, ("%s isn't an Insured OS folder (no Insured OS settings.json and logs folder). "
                          "Pass the folder setup made." % target)
        return target, ""
    found = paths.find_data_folder()
    if found is not None:
        return found, ""
    info = paths.explain_data_folder()
    if info["source"] in paths.MANY_SOURCES:
        return None, info["message"] + " Found: " + ", ".join(info["candidates"])
    if info["source"] in (paths.SOURCE_SETTINGS_DAMAGED, paths.SOURCE_POINTER_BROKEN):
        return None, info["message"]
    if info["source"] == paths.SOURCE_DEFAULT and not paths.is_cowork():
        desk = data_folder.desktop_data_folder()
        if paths.looks_like_data_folder(desk):
            return desk, ""
    return None, ("I can't find your Insured OS folder yet. Run setup to make it, "
                  "or pass --data-dir with the folder.")


def _parse_now(text):
    if not text:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def _size(n: int) -> str:
    return backup.size_text(n)


def _available_line(available) -> str:
    if not available:
        return "Sync apps on this computer: none found."
    return "Sync apps on this computer: %s." % ", ".join(
        "%s (%s)" % (backup.PROVIDER_NAMES.get(a["provider"], a["provider"]), a["folder"]) for a in available)


def _detect(args) -> int:
    folder, problem = _find_folder(args.data_dir, must_be_ours=False)
    if folder is None:
        return _problem(problem, args.json)
    result = backup.detect(folder)
    lines = [result["sentence"]]
    if result["provider"] != "none":
        lines.append("How I know: %s." % result["reason"])
    if result.get("hint") == backup.HINT_ICLOUD_DESKTOP:
        lines.append("iCloud may be keeping your Desktop and Documents in sync, but I couldn't tell for sure.")
    lines.append(_available_line(result.get("available") or []))
    _print(result, args.json, lines)
    return 0


def _run(args, now) -> int:
    folder, problem = _find_folder(args.data_dir, must_be_ours=True)
    if folder is None:
        return _problem(problem, args.json)
    try:
        current = settings.load(folder)
    except settings.SettingsError as exc:
        return _problem(str(exc), args.json)
    saved = current.get("backup") if isinstance(current.get("backup"), dict) else {}
    if args.if_due:
        check = backup.due(folder, now=now)
        if not check["due"]:
            result = dict(check, skipped=True, reason="not_due")
            _print(result, args.json, ["Your backup isn't due yet. The last one was made %s." % check["last_run"]])
            return 0
    to = args.to or str(saved.get("target") or "")
    if not to.strip():
        return _problem("Tell me where to put the backup with --to, like a USB drive or another disk. "
                        "Nothing was saved.", args.json, code=2)
    keep = args.keep if args.keep is not None else settings.backup_keep(saved)
    try:
        result = backup.run(folder, Path(to).expanduser(), keep=keep, now=now, set_method=args.set_method,
                            if_due=args.if_due)
    except backup.BackupError as exc:
        return _problem(str(exc), args.json)
    if result.get("skipped") is True:
        when = result.get("last_run") or "never"
        _print(result, args.json, ["Your backup isn't due yet. The last one was made %s." % when])
        return 0
    lines = ["Your folder is %s." % _size(result["folder_bytes"]),
             "Backed up your folder to %s (%s)." % (result["zip"], _size(result["bytes"]))]
    if result["removed"]:
        lines.append("Removed %d older backup(s), keeping the newest %s." % (len(result["removed"]), keep))
    if result["skipped"]:
        lines.append("These were open in another program, so they're not in this backup: %s"
                     % ", ".join(result["skipped"]))
    if result.get("warning"):
        lines.append(result["warning"])
    if not result["settings_saved"]:
        lines.append("The backup is made, but I couldn't note it in settings.json. Try again in a moment.")
    _print(result, args.json, lines)
    return 0


def _status(args, now) -> int:
    folder, problem = _find_folder(args.data_dir, must_be_ours=True)
    if folder is None:
        return _problem(problem, args.json)
    try:
        result = backup.status(folder, now=now)
    except settings.SettingsError as exc:
        return _problem(str(exc), args.json)
    _print(result, args.json, [result["sentence"]])
    return 0


def main(argv=None) -> int:
    parser = _Parser(description="Back up the Insured OS data folder.")
    parser.add_argument("command", choices=["detect", "run", "status", "restore-file"], help="choose a backup command")
    parser.add_argument("file_name", nargs="?", help="restore-file: the record to restore")
    parser.add_argument("--from", dest="from_date", help="restore-file: the safety copy's YYYY-MM-DD date")
    parser.add_argument("--confirmed", action="store_true", help="restore a file after the agent says yes")
    parser.add_argument("--data-dir", "--path", dest="data_dir",
                        help="the data folder (default: the one Insured OS finds)")
    parser.add_argument("--to", help="run: the folder to put the backup in (default: backup.target in settings)")
    parser.add_argument("--keep", type=int, default=None, help="run: how many backups to keep (default: by frequency)")
    parser.add_argument("--if-due", action="store_true",
                        help="run: skip quietly when the last backup is younger than the chosen frequency allows")
    parser.add_argument("--set-method", action="store_true",
                        help="run: also set backup.method to plugin (it's only set on its own when blank or none)")
    parser.add_argument("--now", help="the date and time to use, in ISO form (for tests)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of plain sentences")
    args = parser.parse_args(argv)
    try:
        now = _parse_now(args.now)
    except ValueError:
        sys.stderr.write("That didn't work: --now needs a date like 2026-11-18T09:30:00.\n")
        return 2
    if args.command != "run" and (args.to or args.keep is not None or args.set_method or args.if_due):
        sys.stderr.write("That didn't work: --to, --keep, --if-due and --set-method only go with run.\n")
        return 2
    if args.command == "detect":
        return _detect(args)
    if args.command == "run":
        return _run(args, now)
    if args.command == "restore-file":
        if not args.file_name or not args.from_date:
            return _problem("Give the file and its date with --from.", args.json, code=2)
        folder, error = _find_folder(args.data_dir, must_be_ours=True)
        if not folder:
            return _problem(error, args.json)
        try:
            message = backup.restore_snapshot(folder, args.file_name, args.from_date, confirmed=args.confirmed)
        except (OSError, ValueError) as exc:
            return _problem(str(exc), args.json)
        _print({"message": message}, args.json, [message])
        return 0
    return _status(args, now)


if __name__ == "__main__":
    sys.exit(main())
