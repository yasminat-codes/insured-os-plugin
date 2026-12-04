"""Back up the agent's data folder (D46, milestone 1b).

Nothing new is required. Most agents already have something that syncs
their files (OneDrive's Desktop backup on Windows, iCloud "Desktop and
Documents" on a Mac, Google Drive, Dropbox). detect() works out whether
the data folder sits inside one of those, from the folder's real path and
well-known folder names only. It never opens an account file, a settings
file of the sync app or anything with a password in it. When it can't
tell, it says "none" with the reason "couldn't tell", never a guess.

detect() also recommends where the folder should live (D-B, 2026-12-03):
on a Mac, iCloud Drive; on Windows, OneDrive; a sync app already on the
computer is fine too; with none, the plugin's own dated copies. It never
asks whether the folder is "already backed up".

run() writes a dated zip of the whole folder to a place they chose (a USB
drive, a second disk, the sync app's backups folder), keeps the newest
copies (by default 14 for twice-daily and daily, 10 for every 3 days, 8
for weekly) and removes only older zips this tool made in that same place.
With if_due it skips quietly while the last copy is younger than the
frequency allows. It warns plainly when the copy lands on the same drive as
the folder and outside any sync app. A backup holds client data, so it only
ever goes to a folder on their own computer or drive, never to a website or
a service we run.

status() reads what settings.json says about backup and whether the dated
copies are stale: older than twice the chosen interval (or 14 days with no
frequency), or never made.
"""

import os
import platform as _platform
import re
import shutil
import sys
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Dict, List, Mapping, Optional, Tuple

from . import paths, settings

PROVIDERS = ("onedrive", "icloud", "google-drive", "dropbox", "none")
PROVIDER_NAMES = {
    "onedrive": "OneDrive",
    "icloud": "iCloud",
    "google-drive": "Google Drive",
    "dropbox": "Dropbox",
}
STALE_DAYS = 14  # with no frequency chosen
DEFAULT_KEEP = settings.BACKUP_KEEP
# How often each frequency makes a copy, in hours.
INTERVAL_HOURS = {"twice-daily": 12, "daily": 24, "every-3-days": 72, "weekly": 168}
# run --if-due makes a copy once the last one is at least this old: the interval less a little slack, so a
# scheduled run a few minutes early still counts.
DUE_AFTER_HOURS = {"twice-daily": 10, "daily": 20, "every-3-days": 68, "weekly": 164}
# Stale (time to remind) once the last copy is older than twice the interval.
STALE_AFTER_DAYS = {"twice-daily": 1, "daily": 2, "every-3-days": 6, "weekly": 14}
FREQUENCY_WORDS = {"twice-daily": "twice a day", "daily": "every day", "every-3-days": "every 3 days",
                   "weekly": "once a week"}
SNAPSHOT_FOLDER = "Insured OS Backups"
SAME_DRIVE_WARNING = ("This copy is on the same drive as your folder, so it won't help if this computer breaks. "
                      "A USB drive or your iCloud or OneDrive folder is safer.")
COULDNT_TELL = "couldn't tell"
# detect()'s "hint" when the folder is on a Mac's Desktop or in Documents and
# iCloud Drive holds a plain Desktop or Documents folder: the switch may be on,
# or those may be left over from when it was on. Setup asks the agent once.
HINT_ICLOUD_DESKTOP = "icloud-desktop-maybe"
# Room a backup needs beyond the folder's own size: 10% more, and never less
# than 20 MB (the zip's own bookkeeping, a file growing while it's copied).
SPACE_MARGIN_MIN = 20 * 1024 * 1024

ZIP_PREFIX = "insured-os-backup-"
# insured-os-backup-2026-11-18-093000.zip, or -2, -3 ... when two land in the same second.
ZIP_PATTERN = re.compile(r"^insured-os-backup-\d{4}-\d{2}-\d{2}-\d{6}(?:-\d+)?\.zip$")
# The temp name a zip is written under before it's renamed into place.
PARTIAL_PATTERN = re.compile(r"^\.insured-os-backup-.*\.zip\.partial$")


class BackupError(ValueError):
    """A backup that can't go ahead. The message is plain words."""


# ------------------------------------------------------------------ detect


def _system_name(platform: Optional[str]) -> str:
    name = (platform or _platform.system() or "").strip().lower()
    if name.startswith("win") or name in ("nt", "cygwin", "msys"):
        return "windows"
    if name in ("darwin", "mac", "macos", "osx"):
        return "darwin"
    return "linux"


def _parts(path, system: str) -> Tuple[str, ...]:
    """A path as comparable parts. Windows and macOS don't care about
    letter case, so neither does the comparison there."""
    text = str(path)
    pure = PureWindowsPath(text) if system == "windows" else PurePosixPath(text)
    parts = tuple(p for p in pure.parts)
    if system in ("windows", "darwin"):
        parts = tuple(p.lower() for p in parts)
    if system == "windows":
        parts = tuple(p.rstrip("\\/") or p for p in parts)
    return parts


def _inside(path_parts: Tuple[str, ...], root_parts: Tuple[str, ...]) -> bool:
    return len(root_parts) > 0 and path_parts[:len(root_parts)] == root_parts


def _real(path) -> Path:
    """The folder's real path, symlinks followed, without needing it to exist."""
    p = Path(str(path)).expanduser()
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return p.absolute()


def _children(folder: Path, test) -> List[Path]:
    try:
        return sorted(c for c in folder.iterdir() if test(c.name) and c.is_dir())
    except OSError:
        return []


def _icloud_desktop_state(home: Path) -> str:
    """Whether iCloud's "Desktop and Documents Folders" switch is on, by
    folder links only (no settings or account file is read).

    "on"     iCloud Drive's Desktop or Documents is a link that leads to
             ~/Desktop or ~/Documents. That's how macOS joins them while the
             switch is on.
    "maybe"  iCloud Drive holds a plain Desktop or Documents folder. macOS
             leaves those behind, with the old files, when the switch is
             turned off, so a plain folder can't tell on from off.
    "off"    neither is there.
    """
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    state = "off"
    for name in ("Desktop", "Documents"):
        inside = icloud / name
        try:
            if inside.is_symlink():
                if _real(inside) == _real(home / name):
                    return "on"
                state = "maybe"
            elif inside.is_dir():
                state = "maybe"
        except OSError:
            state = "maybe"
    return state


def _roots(home: Path, system: str, env: Mapping[str, str]) -> List[Tuple[str, Path, str]]:
    """(provider, folder, how we know) for every sync folder we can name on
    this computer. Only folder names and locations: nothing is opened."""
    out: List[Tuple[str, Path, str]] = []

    def add(provider: str, folder, how: str) -> None:
        out.append((provider, Path(str(folder)), how))

    # OneDrive: ~/OneDrive, ~/OneDrive - <organisation>, the folders OneDrive
    # names in its own environment variables, and macOS's File Provider spot.
    for child in _children(home, lambda n: n.lower().startswith("onedrive")):
        add("onedrive", child, "the folder is inside your OneDrive folder (%s)" % child.name)
    if system == "windows":
        for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            value = (env.get(var) or "").strip()
            if value:
                add("onedrive", value, "the folder is inside your OneDrive folder")
    cloud = home / "Library" / "CloudStorage"
    if system == "darwin":
        for child in _children(cloud, lambda n: n.lower().startswith("onedrive")):
            add("onedrive", child, "the folder is inside your OneDrive folder")

    # iCloud.
    if system == "darwin":
        icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
        add("icloud", icloud, "the folder is inside iCloud Drive")
        # "Desktop and Documents Folders" in iCloud: one switch covers both.
        if _icloud_desktop_state(home) == "on":
            add("icloud", home / "Desktop", "iCloud keeps your Desktop and Documents folders in sync")
            add("icloud", home / "Documents", "iCloud keeps your Desktop and Documents folders in sync")
    elif system == "windows":
        add("icloud", home / "iCloudDrive", "the folder is inside iCloud Drive")

    # Google Drive for desktop.
    if system == "darwin":
        for child in _children(cloud, lambda n: n.startswith("GoogleDrive")):
            add("google-drive", child, "the folder is inside your Google Drive folder")
    for name in ("Google Drive", "GoogleDrive"):
        add("google-drive", home / name, "the folder is inside your Google Drive folder")
    if system == "linux":
        for name in ("google-drive", "googledrive", "gdrive"):
            add("google-drive", home / name, "the folder is inside your Google Drive folder")

    # Dropbox: ~/Dropbox, ~/Dropbox (Personal), ~/Dropbox (Company), and macOS's File Provider spot.
    for child in _children(home, lambda n: n.lower().startswith("dropbox")):
        add("dropbox", child, "the folder is inside your Dropbox folder")
    if system == "darwin":
        for child in _children(cloud, lambda n: n.lower().startswith("dropbox")):
            add("dropbox", child, "the folder is inside your Dropbox folder")
    return out


def _drive_letter_google(path_text: str, system: str) -> bool:
    """G:\\My Drive\\..., or /mnt/g/My Drive/... seen from WSL: Google Drive
    for desktop's own drive letter."""
    names = {n.lower() for n in paths.MY_DRIVE_NAMES} | {"shared drives", "other computers"}
    if system == "windows":
        pure = PureWindowsPath(path_text)
        return bool(pure.drive) and len(pure.parts) > 1 and pure.parts[1].lower() in names
    parts = PurePosixPath(path_text).parts
    return (len(parts) > 3 and parts[1] == "mnt" and len(parts[2]) == 1
            and parts[3].lower() in names)


def _sentence(provider: str) -> str:
    if provider in PROVIDER_NAMES:
        return "Your folder is backed up by %s." % PROVIDER_NAMES[provider]
    return ("I couldn't tell whether anything backs up your folder, so it may not be backed up yet.")


def detect(data_dir, home=None, platform: Optional[str] = None,
           env: Optional[Mapping[str, str]] = None, surface: Optional[str] = None) -> Dict[str, object]:
    """Which sync app, if any, covers the data folder's real path, and where
    the folder should live.

    {"provider": "onedrive" | "icloud" | "google-drive" | "dropbox" | "none",
     "reason": plain words on how we know (or "couldn't tell"),
     "sentence": one line to say to the agent,
     "path": the real path that was checked,
     "hint": "" or "icloud-desktop-maybe" (provider is "none", the folder
             is on a Mac's Desktop or in Documents, and iCloud Drive holds a
             plain Desktop or Documents folder that may be left over: ask
             the agent once whether iCloud's Desktop and Documents switch is
             on),
     "available": [{"provider", "folder"}] sync app folders that are on this
             computer, whether or not they hold the data folder,
     "os": "mac", "windows", "linux" or "unknown" ("unknown" in Claude's
             desktop app workspace, which can't see the agent's computer),
     "recommended": {"provider": "icloud" | "onedrive" | an available app |
             "plugin", "sentence": one plain line with the reason} (D-B: Mac,
             iCloud Drive; Windows, OneDrive; a sync app already there is
             fine too; nothing, the plugin's dated copies),
     "snapshot_target": a place for the dated copies outside the data
             folder: an "Insured OS Backups" folder beside it inside the same
             sync app when the folder is synced, otherwise ""}

    By path only: symlinks are followed, then the path is compared with the
    sync folders' usual places. home, platform and env can be passed in so
    tests can fake any computer. When the folder sits in more than one (a
    Dropbox folder inside OneDrive, say), the innermost one wins.
    """
    system = _system_name(platform)
    if platform is not None:
        os_name = {"darwin": "mac", "windows": "windows"}.get(system, "linux")
    elif paths.is_cowork(surface):
        os_name = "unknown"
    else:
        os_name = {"Darwin": "mac", "Windows": "windows", "Linux": "linux"}.get(_platform.system(), "unknown")
    env = os.environ if env is None else env
    if home is None:
        profile = (env.get("USERPROFILE") or "").strip() if system == "windows" else ""
        home = Path(profile) if profile else paths._home()
    home = _real(home)
    raw_text = str(data_dir)
    real = _real(data_dir)
    path_parts = _parts(real, system)

    roots = _roots(home, system, env)
    best: Optional[Tuple[int, str, str, Optional[Path]]] = None
    for provider, folder, how in roots:
        root_parts = _parts(_real(folder), system)
        if _inside(path_parts, root_parts) and (best is None or len(root_parts) > best[0]):
            best = (len(root_parts), provider, how, _real(folder))
    if best is None and (_drive_letter_google(raw_text, system) or _drive_letter_google(str(real), system)):
        best = (0, "google-drive", "the folder is on Google Drive's own drive", None)

    available = _available(roots, home, system)
    if best is None:
        hint = ""
        if system == "darwin" and _icloud_desktop_state(home) == "maybe":
            for name in ("Desktop", "Documents"):
                if _inside(path_parts, _parts(_real(home / name), system)):
                    hint = HINT_ICLOUD_DESKTOP
        return {"provider": "none", "reason": COULDNT_TELL, "sentence": _sentence("none"), "path": str(real),
                "hint": hint, "available": available, "os": os_name,
                "recommended": recommend("none", os_name, available), "snapshot_target": ""}
    _depth, provider, how, root = best
    return {"provider": provider, "reason": how, "sentence": _sentence(provider), "path": str(real),
            "hint": "", "available": available, "os": os_name,
            "recommended": recommend(provider, os_name, available),
            "snapshot_target": _snapshot_spot(real, root, system)}


RECOMMEND_MAC = ("I'd keep your folder in iCloud Drive: it's already on your Mac, copies your folder to your "
                 "Apple account as you work, and needs nothing new.")
RECOMMEND_WINDOWS = ("I'd keep your folder in OneDrive: it comes with Windows, copies your folder to your "
                     "Microsoft account as you work, and needs nothing new.")
RECOMMEND_UNKNOWN = ("From Claude's workspace I can't see which computer you're on. On a Mac, iCloud Drive is the "
                     "easy choice, and on Windows it's OneDrive: both copy your folder to your account as you "
                     "work. If you'd rather not, I'll make dated copies to a place you pick.")
RECOMMEND_PLUGIN = ("Nothing on this computer copies your files anywhere yet, so I'd make dated copies of your "
                    "folder to a place you pick, like a USB drive.")


def recommend(provider: str, os_name: str, available: List[Dict[str, str]]) -> Dict[str, str]:
    """Where the folder should live, with one plain reason (D-B). Never asks whether it's already backed up."""
    if provider in PROVIDER_NAMES:
        name = "iCloud Drive" if provider == "icloud" else PROVIDER_NAMES[provider]
        return {"provider": provider,
                "sentence": "Your folder is already in %s, which copies it to your account as you work, so "
                            "there's nothing new to set up." % name}
    if os_name == "mac":
        return {"provider": "icloud", "sentence": RECOMMEND_MAC}
    if os_name == "windows":
        return {"provider": "onedrive", "sentence": RECOMMEND_WINDOWS}
    if available:
        app = available[0]["provider"]
        return {"provider": app,
                "sentence": "I'd keep your folder in %s: it's already on this computer, copies your folder to "
                            "your account as you work, and needs nothing new." % PROVIDER_NAMES.get(app, app)}
    if os_name == "unknown":
        return {"provider": "plugin", "sentence": RECOMMEND_UNKNOWN}
    return {"provider": "plugin", "sentence": RECOMMEND_PLUGIN}


def _snapshot_spot(real: Path, root: Optional[Path], system: str) -> str:
    """"Insured OS Backups" beside the data folder, when that spot is still inside the same sync app."""
    parent = real.parent
    if parent == real:
        return ""
    if root is not None:
        if not _inside(_parts(parent, system), _parts(root, system)):
            return ""
    elif len(parent.parts) < 2:  # a drive's own root: no room for a sibling inside the sync app
        return ""
    return str(parent / SNAPSHOT_FOLDER)


def _available(roots, home: Path, system: str) -> List[Dict[str, str]]:
    """[{"provider", "folder"}] for every sync app folder that's really on this
    computer, by folder only, so setup can suggest the one they already have.
    The Desktop and Documents entries iCloud adds aren't sync folders of
    their own and are left out; iCloud Drive itself stands for them."""
    out: List[Dict[str, str]] = []
    seen = set()
    skip = {_parts(_real(home / "Desktop"), system), _parts(_real(home / "Documents"), system)}
    extra: List[Tuple[str, Path]] = []
    if system == "windows" and os.name == "nt":
        # Google Drive for desktop's own drive letter (G: by default), on a real Windows computer only.
        for candidate in paths.google_drive_candidates(home=home, system="Windows"):
            if PureWindowsPath(str(candidate)).drive and len(PureWindowsPath(str(candidate)).parts) == 2:
                extra.append(("google-drive", Path(str(candidate))))
    for provider, folder in [(p, f) for p, f, _how in roots] + extra:
        real = _real(folder)
        key = _parts(real, system)
        if key in seen or key in skip:
            continue
        try:
            if not real.is_dir():
                continue
        except OSError:
            continue
        seen.add(key)
        out.append({"provider": provider, "folder": str(real)})
    return out


# --------------------------------------------------------------------- run


def _now(now: Optional[datetime]) -> datetime:
    value = now or datetime.now()
    if value.tzinfo is not None:
        value = value.astimezone().replace(tzinfo=None)
    return value.replace(microsecond=0)


SNAPSHOT_FILES = {
    "logs/opt-outs.csv", "logs/consent-log.csv", "logs/touch-log.csv", "logs/approvals.jsonl",
    "tasks.csv", "rules/my-rules.json",
}
_PROTECTED_RESTORES = {"logs/opt-outs.csv", "logs/consent-log.csv", "logs/approvals.jsonl"}


def _snapshot_area(root):
    area = root / "logs" / ".snapshots"
    if not area.resolve().is_relative_to(root):
        raise BackupError("The safety copy folder is outside your records.")
    return area


def _atomic_copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        name = Path(temp.name)
    try:
        shutil.copy2(source, name)
        os.replace(name, target)
    finally:
        name.unlink(missing_ok=True)


def snapshot(data_dir, files, now=None):
    """Keep one copy of each named file per day for 14 days."""
    root = Path(data_dir).resolve()
    today = _now(now).date()
    area = _snapshot_area(root)
    for rel in files:
        if rel not in SNAPSHOT_FILES:
            raise BackupError("That file doesn't have daily safety copies.")
        source = root / rel
        target = area / today.isoformat() / rel
        if not source.is_file():
            continue
        if not source.resolve().is_relative_to(root) or not target.resolve().is_relative_to(area):
            raise BackupError("The file is outside your records.")
        with paths.file_lock(root / "settings.json"):
            if not target.exists():
                _atomic_copy(source, target)
    if not area.is_dir():
        return
    cutoff = today - timedelta(days=13)
    for candidate in area.iterdir():
        if candidate.is_dir() and not candidate.is_symlink():
            try:
                saved_date = date.fromisoformat(candidate.name)
            except ValueError:
                continue
            if saved_date < cutoff:
                shutil.rmtree(candidate)


def snapshot_target(path):
    path = Path(path)
    if path.name == "tasks.csv":
        return path.parent, "tasks.csv"
    rel = f"{path.parent.name}/{path.name}"
    return (path.parent.parent, rel) if rel in SNAPSHOT_FILES else None


def snapshot_before(path):
    target = snapshot_target(path)
    if target:
        root, rel = target
        try:
            snapshot(root, [rel])
        except (OSError, BackupError):
            print(f"I couldn't save today's safety copy of {rel}.", file=sys.stderr)


def restore_snapshot(data_dir, name, day, confirmed=False):
    root = Path(data_dir).resolve()
    rel = next((rel for rel in SNAPSHOT_FILES if name in (rel, Path(rel).name)), None)
    if rel is None:
        raise BackupError("Choose a file that has daily safety copies.")
    area = _snapshot_area(root)
    path = root / rel
    saved = area / date.fromisoformat(day).isoformat() / rel
    if (not saved.is_file() or not saved.resolve().is_relative_to(area)
            or not path.resolve().is_relative_to(root)):
        raise BackupError("I couldn't find that safety copy.")
    if not confirmed:
        return f"I can restore {rel} from {day} after your okay."
    with paths.file_lock(root / "settings.json"):
        if rel in _PROTECTED_RESTORES and path.exists():
            if not set(path.read_bytes().splitlines()).issubset(saved.read_bytes().splitlines()):
                raise BackupError("This safety copy would remove newer stop, consent or approval entries. I kept the current file.")
        if path.exists():
            archive = path.with_name(path.name + ".before-restore-" + date.today().isoformat())
            base = archive
            i = 2
            while archive.exists():
                archive = base.with_name(base.name + f"-{i}")
                i += 1
            _atomic_copy(path, archive)
        _atomic_copy(saved, path)
    return f"Restored {rel} from {day}."


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def _zip_name(to: Path, stamp: datetime) -> Path:
    base = ZIP_PREFIX + stamp.strftime("%Y-%m-%d-%H%M%S")
    candidate = to / (base + ".zip")
    n = 2
    while candidate.exists():
        candidate = to / ("%s-%d.zip" % (base, n))
        n += 1
    return candidate


def _skip_dir(rel_parts: Tuple[str, ...]) -> bool:
    """skill-state/<skill>/tmp holds scratch files, not the agent's data."""
    return (len(rel_parts) == 3 and rel_parts[0] == "skill-state" and rel_parts[2] == "tmp")


def _files_to_zip(root: Path) -> List[Path]:
    out: List[Path] = []
    for folder, dirs, files in os.walk(str(root), followlinks=False):
        here = Path(folder)
        rel = here.relative_to(root).parts
        keep_dirs = []
        for d in sorted(dirs):
            sub = here / d
            if sub.is_symlink() or _skip_dir(rel + (d,)):
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
        for name in sorted(files):
            p = here / name
            if p.is_symlink() or ZIP_PATTERN.match(name) or PARTIAL_PATTERN.match(name):
                continue  # never pull in a file from outside, or an earlier backup
            out.append(p)
    return out


def _backups_in(to: Path) -> List[Path]:
    """Zips this tool made in `to`, newest first (the name holds the date)."""
    try:
        found = [p for p in to.iterdir() if ZIP_PATTERN.match(p.name) and p.is_file() and not p.is_symlink()]
    except OSError:
        return []

    def key(p: Path):
        m = re.match(r"^insured-os-backup-(\d{4}-\d{2}-\d{2}-\d{6})(?:-(\d+))?\.zip$", p.name)
        return (m.group(1), int(m.group(2) or 1)) if m else ("", 0)

    return sorted(found, key=key, reverse=True)


def check_target(data_dir, to) -> Path:
    """The backup folder's real path, or BackupError when it's a place a
    backup must never go: inside the data folder (the backup would back up
    itself and vanish with the folder) or inside the plugin folder (plugin
    updates replace it)."""
    root = _real(data_dir)
    target = _real(to)
    if _is_within(target, root):
        raise BackupError("That spot is inside your Insured OS folder, so a backup there would be lost "
                          "along with the folder. Pick a different place, like a USB drive or another disk.")
    if paths.is_inside_plugin(target):
        raise BackupError("That spot is inside the Insured OS plugin, and plugin updates replace it. "
                          "Pick a different place, like a USB drive or another disk.")
    if target.exists() and not target.is_dir():
        raise BackupError("There's a file at that spot, not a folder: %s" % target)
    return target


def size_text(n) -> str:
    """Bytes in plain words: 512 bytes, 3.4 KB, 12.0 MB, 1.2 GB."""
    n = float(max(0, int(n)))
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "bytes" else ("%.1f %s" % (n, unit))
        n = n / 1024.0
    return "%d bytes" % n


def _files_size(files: List[Path]) -> int:
    total = 0
    for f in files:
        try:
            total += f.stat().st_size
        except OSError:
            pass  # gone or locked; the zip step reports it
    return total


def folder_size(data_dir) -> int:
    """Bytes a backup of the data folder would hold before it's compressed
    (the same files run() zips)."""
    return _files_size(_files_to_zip(_real(data_dir)))


def space_needed(folder_bytes: int) -> int:
    """Free space a backup needs: the folder's size plus a margin (10%, at
    least SPACE_MARGIN_MIN). A zip is rarely bigger than what goes in."""
    return int(folder_bytes) + max(SPACE_MARGIN_MIN, int(folder_bytes) // 10)


def _free_bytes(target: Path) -> Optional[int]:
    """Free space where target is (or would be made), or None when it can't
    be read. Walks up to the nearest folder that exists, so nothing is made
    just to ask."""
    probe = target
    while True:
        try:
            if probe.is_dir():
                return shutil.disk_usage(str(probe)).free
        except OSError:
            return None
        if probe.parent == probe:
            return None
        probe = probe.parent


def check_space(target: Path, folder_bytes: int) -> Optional[int]:
    """Free bytes at target, or BackupError (plain words) when there isn't
    room for the folder plus the margin. None when free space can't be read
    (the write itself still fails cleanly if the disk fills)."""
    free = _free_bytes(target)
    if free is not None and free < space_needed(folder_bytes):
        raise BackupError("Your Insured OS folder is about %s, and there's only %s free at %s, so I didn't "
                          "start the backup. Free up some space there or pick a different place, like a USB "
                          "drive or another disk." % (size_text(folder_bytes), size_text(free), target))
    return free


def due(data_dir, now: Optional[datetime] = None) -> Dict[str, object]:
    """Whether a dated copy is due, from backup.frequency and backup.last_run.

    {"due": bool, "frequency": str, "last_run": str, "hours_since": float or None, "due_after_hours": int or None}
    Due when there's no copy yet, no frequency is chosen, or the last copy is at least DUE_AFTER_HOURS old.
    """
    current = settings.load(data_dir)
    raw = current.get("backup") if isinstance(current.get("backup"), dict) else {}
    frequency = str(raw.get("frequency") or "").strip().lower()
    last_run = str(raw.get("last_run") or "")
    when = _parse_when(last_run)
    hours = None if when is None else max(0.0, (_now(now) - when).total_seconds() / 3600.0)
    after = DUE_AFTER_HOURS.get(frequency)
    is_due = when is None or after is None or hours >= after
    return {"due": is_due, "frequency": frequency, "last_run": last_run,
            "hours_since": None if hours is None else round(hours, 1), "due_after_hours": after}


def _device(path: Path) -> Optional[int]:
    probe = path
    while True:
        try:
            if probe.exists():
                return os.stat(str(probe)).st_dev
        except OSError:
            return None
        if probe.parent == probe:
            return None
        probe = probe.parent


def same_drive(data_dir, to, home=None, platform: Optional[str] = None,
               env: Optional[Mapping[str, str]] = None) -> bool:
    """True when the backup spot is on the same disk as the data folder and not inside a sync app, so the
    copy wouldn't survive the computer breaking (F9)."""
    root, target = _real(data_dir), _real(to)
    a, b = _device(root), _device(target)
    if a is None or b is None or a != b:
        return False
    return detect(target, home=home, platform=platform, env=env)["provider"] == "none"


def run(data_dir, to, keep: Optional[int] = None, now: Optional[datetime] = None,
        set_method: bool = False, if_due: bool = False, home=None, platform: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None) -> Dict[str, object]:
    """Zip the whole data folder into `to` and keep the newest `keep` zips.

    {"zip": path of the new zip, "removed": [older zips removed],
     "bytes": size of the new zip, "files": how many files went in,
     "folder_bytes": the folder's size before compressing,
     "free_bytes": free space at `to` before the backup (None if unknown),
     "skipped": [files that couldn't be read, relative to the folder],
     "method_set": bool (backup.method was set to "plugin"),
     "settings_saved": bool, "keep": int,
     "same_drive": bool, "warning": plain words or ""}

    if_due: when the last copy is younger than the frequency allows (see
    due()), nothing is written and it returns {"skipped": True, "reason":
    "not_due", "frequency", "last_run", "hours_since", "due_after_hours"}.
    keep: None uses backup.keep, else the frequency's default (settings.backup_keep).
    same_drive/warning: the copy is on the same disk as the folder and outside any sync app (F9); it's still
    made, and the warning says so plainly.
    Before writing, checks `to` has room for the folder plus a margin and
    refuses in plain words when it doesn't.
    The zip is written under a temp name and renamed when it's whole.
    Skips skill-state/*/tmp, symlinks and any backup zip this tool made.
    Only files in `to` named like this tool's zips are ever removed.
    Records backup.last_run and backup.target in settings.json. Sets
    backup.method to "plugin" only when it's blank or "none" (or set_method
    is True), so a one-off backup never overrides an agent who chose their
    sync app. Raises BackupError (plain words) when it can't go ahead.
    """
    if if_due and paths.looks_like_data_folder(_real(data_dir)):
        check = due(data_dir, now=now)
        if not check["due"]:
            return dict(check, skipped=True, reason="not_due")
    if keep is None:
        try:
            keep = settings.backup_keep(settings.load(data_dir).get("backup"))
        except settings.SettingsError:
            keep = DEFAULT_KEEP
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        raise BackupError("keep has to be a whole number, like 8.")
    if keep < 1:
        raise BackupError("keep has to be 1 or more, so there's always at least one backup.")
    root = _real(data_dir)
    if not paths.looks_like_data_folder(root):
        raise BackupError("%s isn't an Insured OS folder (no Insured OS settings.json and logs folder), "
                          "so I didn't back it up." % root)
    target = check_target(root, to)
    files = _files_to_zip(root)
    folder_bytes = _files_size(files)
    free = check_space(target, folder_bytes)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError("I couldn't make the backup folder %s (%s). Check the drive is plugged in "
                          "and try again." % (target, exc.__class__.__name__))

    stamp = _now(now)
    final = _zip_name(target, stamp)
    partial = target / (".%s.partial" % final.name)
    top = root.name or "Insured OS"
    skipped: List[str] = []
    count = 0
    try:
        with zipfile.ZipFile(str(partial), "w", compression=zipfile.ZIP_DEFLATED,
                             strict_timestamps=False) as zf:
            for f in files:
                rel = f.relative_to(root).as_posix()
                try:
                    zf.write(str(f), arcname=top + "/" + rel)
                    count += 1
                except OSError:
                    skipped.append(rel)  # open in another program right now; the rest still goes in
        os.replace(str(partial), str(final))
    except BaseException as exc:
        try:
            partial.unlink()
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise BackupError("The backup couldn't be written to %s (%s). Check there's space and the "
                              "drive is plugged in, then try again." % (target, exc.__class__.__name__))
        raise

    removed: List[str] = []
    for old in _backups_in(target)[keep:]:
        try:
            old.unlink()
            removed.append(str(old))
        except OSError:
            pass  # deletes blocked here (Cowork can): the extra zip stays, nothing else is touched

    saved = True
    method_set = False
    try:
        record = {"last_run": stamp.isoformat(), "target": str(target)}
        if set_method or _method_open(root):
            record["method"] = "plugin"
            method_set = True
        settings.update(root, {"backup": record})
    except (settings.SettingsError, OSError, TimeoutError):
        saved = False
        method_set = False
    on_same_drive = same_drive(root, target, home=home, platform=platform, env=env)
    return {"zip": str(final), "removed": removed, "bytes": final.stat().st_size, "files": count,
            "folder_bytes": folder_bytes, "free_bytes": free, "skipped": skipped,
            "method_set": method_set, "settings_saved": saved, "keep": keep,
            "same_drive": on_same_drive, "warning": SAME_DRIVE_WARNING if on_same_drive else ""}


def _method_open(root: Path) -> bool:
    """True when backup.method is blank or "none": no choice to keep."""
    raw = settings.load(root).get("backup")
    method = raw.get("method") if isinstance(raw, dict) else ""
    return str(method or "").strip().lower() in ("", "none")


# ------------------------------------------------------------------ status


def _parse_when(text) -> Optional[datetime]:
    if not isinstance(text, str) or not text.strip():
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    return when


def _days_text(days: int) -> str:
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    return "%d days ago" % days


def _target_name(target: str) -> str:
    """The backup folder's last name ("Insured OS Backups"), never the path to it; "" when there's none."""
    text = str(target or "").strip().rstrip("/\\")
    if not text:
        return ""
    return re.split(r"[\\/]", text)[-1].strip()


def status(data_dir, now: Optional[datetime] = None) -> Dict[str, object]:
    """What settings.json says about backup, in plain words.

    {"method", "provider", "target", "last_run", "keep", "frequency",
     "days_since": int or None, "stale": bool, "should_remind": bool, "sentence": str}

    Dated copies are on when backup.method is "plugin" or a frequency is
    chosen (a sync app plus dated copies, D-B). Then stale is True when no
    copy was made yet, or the last one is older than twice the chosen
    interval (twice-daily 1 day, daily 2 days, every-3-days 6 days, weekly
    14 days; no frequency 14 days). A sync app on its own looks after
    itself, and "none" or blank means the agent hasn't chosen (setup offers
    it, once). should_remind is stale unless backup reminders are off.
    keep is how many copies are kept (backup.keep, else the frequency's default).
    """
    current = settings.load(data_dir)
    raw = current.get("backup")
    backup = dict(settings.default_backup())
    if isinstance(raw, dict):
        backup.update(raw)
    method = str(backup.get("method") or "").strip().lower()
    provider = str(backup.get("provider") or "").strip().lower()
    frequency = str(backup.get("frequency") or "").strip().lower()
    if frequency not in INTERVAL_HOURS:
        frequency = ""
    target = str(backup.get("target") or "")
    last_run = str(backup.get("last_run") or "")
    when = _parse_when(last_run)
    today = _now(now)
    days = None if when is None else max(0, (today.date() - when.date()).days)
    copies_on = method == "plugin" or (frequency != "" and method != "none")
    stale_days = STALE_AFTER_DAYS.get(frequency, STALE_DAYS)
    schedule = (" You chose a copy %s." % FREQUENCY_WORDS[frequency]) if frequency else ""

    stale = False
    if copies_on:
        stale = when is None or (today - when) > timedelta(days=stale_days) or (
            not frequency and (today - when) >= timedelta(days=STALE_DAYS))
        lead = ""
        if method == "sync" and PROVIDER_NAMES.get(provider):
            lead = "Your folder is kept in %s. " % PROVIDER_NAMES[provider]
        if when is None:
            sentence = lead + "Your dated backups are set up, but none has been made yet." + schedule
        elif stale:
            sentence = (lead + "Your last dated backup was %s, on %s.%s It's a good time to make a fresh one."
                        % (_days_text(days), when.strftime("%B %d, %Y").replace(" 0", " "), schedule))
        else:
            # Never the full path in a sentence the agent hears: the folder's last name at most.
            where = _target_name(target)
            sentence = lead + "Your last dated backup was %s%s.%s" % (
                _days_text(days), (", to your %s folder" % where) if where else "", schedule)
    elif method == "sync":
        name = PROVIDER_NAMES.get(provider)
        sentence = ("Your folder is backed up by %s." % name) if name else (
            "Your folder is backed up by the sync app on your computer.")
    elif method == "none":
        sentence = "You chose not to back up your folder for now. You can turn it on any time."
    else:
        sentence = "Backup isn't set up yet."
    return {"method": method, "provider": provider, "target": target, "last_run": last_run,
            "keep": settings.backup_keep(backup), "frequency": frequency, "days_since": days, "stale": stale,
            "should_remind": stale and settings.preference_on(current, "backup_reminders"),
            "sentence": sentence}
