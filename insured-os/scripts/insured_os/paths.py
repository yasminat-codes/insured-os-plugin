"""Find the agent's data folder.

The data folder (the agent's "brain") lives on the agent's own computer,
never inside the plugin folder. We look for it in this order:

1. The environment variable INSURED_OS_DATA.
2. The pointer file ~/.insured-os/config.json, written by setup:
   {"data_folder": "<absolute path>"}. In Cowork the pointer lives in the
   session's own home, so it lasts for that session: setup writes it when
   the agent says which of two folders is theirs, and the hooks then see it.
3. Cowork connected folders. Cowork runs in a fresh session each time, so
   the pointer file isn't there. The agent's folders are mounted under
   ~/mnt/<folder name>. We look at ~/mnt/*, ~/mnt/*/* and
   ~/mnt/*/My Drive/* (a whole Google Drive connected) for a folder that
   holds a settings.json with the Insured OS marker (or a data_version key)
   and a logs folder. Cowork's own scratch folders (outputs, uploads) are
   left out. Exactly one match is used. More than one is ambiguous: we pick
   none and say why, because reading the wrong folder could miss an opt-out.
4. The default spot, ~/insured-os-data.

The first two are explicit choices. If one of them is set but the folder
isn't there, or the pointer file is damaged, find_data_folder() returns
None instead of quietly falling back to a different folder. A safety check
that reads the wrong folder could miss an opt-out, so a clear "not found"
is the safer answer. missing_folder_message() says why in plain words.

Writing: write_text_safely() never needs to delete or rename over a file
for the write to land (Cowork can block both in connected folders), and
file_lock() keeps two writers from losing each other's changes.
"""

import contextlib
import errno
import json
import os
import platform
import random
import re
import threading
import time
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Dict, Iterator, List, Optional, Tuple

DATA_ENV = "INSURED_OS_DATA"
POINTER_DIR_NAME = ".insured-os"
POINTER_FILE_NAME = "config.json"
DEFAULT_FOLDER_NAME = "insured-os-data"
MOUNT_DIR_NAME = "mnt"
SETTINGS_FILE_NAME = "settings.json"
MARKER_KEY = "insured_os"

# Sources resolve_data_folder() can report.
SOURCE_ENV = "env"
SOURCE_POINTER = "pointer"
SOURCE_COWORK = "cowork"
SOURCE_COWORK_MANY = "cowork-many"
SOURCE_POINTER_BROKEN = "pointer-broken"
SOURCE_DEFAULT = "default"
SOURCE_SETTINGS_DAMAGED = "settings-damaged"
SOURCE_DESKTOP = "desktop"
SOURCE_LOCAL_MANY = "local-many"
# More than one Insured OS folder and nothing says which: never guess.
MANY_SOURCES = ("cowork-many", "local-many")

# Surface override for the rare computer where the guess is wrong.
SURFACE_ENV = "INSURED_OS_SURFACE"

# Google Drive for desktop names the "My Drive" folder in the computer's
# language. These are the common ones.
MY_DRIVE_NAMES = (
    "My Drive",
    "Meine Ablage",
    "Mi unidad",
    "Mon Drive",
    "Il mio Drive",
    "Meu Drive",
    "Mijn Drive",
)


def _home() -> Path:
    """The user's home folder. Tests patch this."""
    return Path.home()


def _expand(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value.strip())))


def plugin_root() -> Path:
    """The insured-os plugin folder (scripts/insured_os/paths.py -> insured-os/)."""
    return Path(__file__).resolve().parents[2]


def pointer_file() -> Path:
    """Where setup writes the pointer to the data folder."""
    return _home() / POINTER_DIR_NAME / POINTER_FILE_NAME


def default_data_folder() -> Path:
    return _home() / DEFAULT_FOLDER_NAME


def _parse_pointer_text(text: str):
    """The pointer's JSON as a dict, or None. Forgives a byte-order mark and a
    Windows path typed by hand with single backslashes (C:\\Users\\Ana\\...)."""
    text = text.lstrip("\ufeff")
    for candidate in (text, text.replace("\\", "\\\\")):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(data, dict):
            return None
        folder = data.get("data_folder")
        if candidate is text and isinstance(folder, str) and any(c in folder for c in "\n\r\t\b\f"):
            continue  # "C:\new" read as a line break: it was a single backslash
        return data
    return None


def pointer_state() -> Tuple[str, Optional[Path]]:
    """("none", None) when there's no pointer file, ("ok", folder) when it
    names a folder, and ("broken", None) when the file is there but can't be
    read or names no folder."""
    pf = pointer_file()
    if not pf.exists():
        return "none", None
    try:
        raw = pf.read_bytes()
    except OSError:
        return "broken", None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    data = _parse_pointer_text(text)
    if data is None:
        return "broken", None
    value = data.get("data_folder")
    if not isinstance(value, str) or not value.strip():
        return "broken", None
    return "ok", _expand(value)


def read_pointer() -> Optional[Path]:
    """The folder named in the pointer file, or None if there is no usable pointer."""
    state, folder = pointer_state()
    return folder if state == "ok" else None


def write_pointer(data_dir) -> Path:
    """Save the pointer file so every script can find the data folder. Returns the pointer path."""
    pf = pointer_file()
    pf.parent.mkdir(parents=True, exist_ok=True)
    target = Path(data_dir).expanduser().resolve()
    existing = {}
    if pf.is_file():
        try:
            loaded = _parse_pointer_text(pf.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                existing = loaded
        except OSError:
            existing = {}
    existing["data_folder"] = str(target)
    write_text_safely(pf, json.dumps(existing, indent=2) + "\n")
    return pf


# ---------------------------------------------------------------- safe writes


def _temp_name(path: Path) -> Path:
    """A temp file next to path, unique per write (process id plus random), hidden."""
    return path.with_name(".%s.%d-%06x.tmp" % (path.name, os.getpid(), random.getrandbits(24)))


def _fsync(fh) -> None:
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError:
        pass  # some network and sync folders don't support it; the write still stands


def _write_in_place(path: Path, data: bytes) -> None:
    """Overwrite path's contents without deleting or renaming anything, then
    read it back to make sure it landed. The old contents go to a fixed
    .<name>.bak next to it first (overwritten each time, never deleted), so
    a crash halfway through can be undone from there."""
    try:
        if path.is_file():
            old = path.read_bytes()
            if old:
                with open(backup_path(path), "wb") as fh:
                    fh.write(old)
                    _fsync(fh)
    except OSError:
        pass  # no backup possible; the write below is still read back
    with open(path, "wb") as fh:
        fh.write(data)
        _fsync(fh)
    with open(path, "rb") as fh:
        if fh.read() != data:
            raise OSError(errno.EIO, "the file didn't save correctly", str(path))


def backup_path(path) -> Path:
    """Where an in-place save keeps the file's previous contents: .<name>.bak."""
    path = Path(path)
    return path.with_name("." + path.name + ".bak")


# Folders where swapping a file in by renaming is refused (Cowork connected
# folders can block it). Remembered in this process and in a small fixed
# marker file in the folder, so later saves write in place straight away
# instead of leaving one more temp file behind each time.
IN_PLACE_MARKER = ".insured-os-in-place"
_in_place_dirs = set()


def _writes_in_place(folder: Path) -> bool:
    key = str(folder)
    if key in _in_place_dirs:
        return True
    try:
        if (folder / IN_PLACE_MARKER).is_file():
            _in_place_dirs.add(key)
            return True
    except OSError:
        pass
    return False


def _remember_in_place(folder: Path) -> None:
    _in_place_dirs.add(str(folder))
    try:
        with open(folder / IN_PLACE_MARKER, "w", encoding="utf-8") as fh:
            fh.write("Insured OS saves files in this folder in place, because renaming files here isn't allowed.\n")
    except OSError:
        pass


def write_text_safely(path, text: str, encoding: str = "utf-8") -> Path:
    """Write a whole file so no reader ever sees half of it.

    Writes a temp file with a name no other writer uses, flushes it to disk,
    then swaps it in. On Windows a swap refused because another program has
    the file open for a moment is tried again a few times. If the swap is
    still refused (a Cowork connected folder can block replacing a file),
    the file is overwritten in place (its old contents kept in .<name>.bak)
    and read back to check it. The temp file is then removed if the folder
    allows it, or emptied if it doesn't, and the folder is remembered (a
    fixed .insured-os-in-place file), so later saves there write in place
    straight away and don't leave a new temp file each time.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode(encoding)
    if _writes_in_place(path.parent):
        _write_in_place(path, data)
        return path
    tmp = _temp_name(path)
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            _fsync(fh)
    except OSError:
        # Can't even make a temp file next to it: write in place.
        _write_in_place(path, data)
        return path
    tries = 5 if os.name == "nt" else 1
    for attempt in range(tries):
        try:
            os.replace(str(tmp), str(path))
            return path
        except PermissionError:
            if attempt + 1 < tries:
                time.sleep(0.2)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES, errno.EBUSY, errno.EXDEV):
                _discard(tmp)
                raise
            break
    _remember_in_place(path.parent)
    try:
        _write_in_place(path, data)
    finally:
        _discard(tmp)
    return path


def _discard(tmp: Path) -> None:
    """Remove a temp file; where deleting is blocked, empty it instead."""
    try:
        tmp.unlink()
    except OSError:
        try:
            with open(tmp, "wb"):
                pass
        except OSError:
            pass


_held_locks: Dict[str, int] = {}
_held_guard = threading.Lock()

# One hidden lock file per folder, the same name every time (iteration 9).
LOCK_FILE_NAME = ".insured-os.lock"


def lock_path_for(path) -> Path:
    """The lock file that guards path: .insured-os.lock in the same folder."""
    return Path(path).parent / LOCK_FILE_NAME


def _try_lock(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _still_there(fh, lock_path: Path) -> bool:
    """Is the file we hold still the one at lock_path? Another writer removes
    the lock file when it's done, so the one we waited on may be gone."""
    try:
        mine = os.fstat(fh.fileno())
        there = os.stat(str(lock_path))
    except FileNotFoundError:
        return False
    except OSError:
        return True  # can't tell on this drive: go ahead, as before
    if not mine.st_ino or not there.st_ino:
        return True  # this drive doesn't give files a number to compare
    return os.path.samestat(mine, there)


def _remove_quietly(p: Path) -> None:
    try:
        os.unlink(str(p))
    except OSError:
        pass  # the folder doesn't allow deletes (Cowork can block them): the same name is reused next time


@contextlib.contextmanager
def file_lock(path, timeout: float = 15.0) -> Iterator[None]:
    """Hold a lock while reading, changing and saving path. Only writers take it.

    Uses the operating system's own lock on one small hidden file in the
    same folder, always named .insured-os.lock, so every writer in that
    folder agrees on it. When the write is done the lock file is removed if
    the folder allows deletes. Where it doesn't (a Cowork connected folder
    with deletes off), the file stays and the same name is reused next time,
    so at most one is ever left per folder. The lock is let go on its own if
    a process stops. The same process can take it again inside itself.
    Where the folder doesn't support locks at all (some network drives), it
    goes ahead without one: every write is still whole, only a rare lost
    change is possible. Raises TimeoutError if another writer holds it too long.
    """
    path = Path(path)
    lock_path = lock_path_for(path)
    key = str(lock_path.parent.resolve() / LOCK_FILE_NAME) if lock_path.parent.exists() else str(lock_path)
    with _held_guard:
        if _held_locks.get(key):
            _held_locks[key] += 1
            reentered = True
        else:
            reentered = False
    if reentered:
        try:
            yield
        finally:
            with _held_guard:
                _held_locks[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = None
    locked = False
    deadline = time.monotonic() + timeout
    while True:
        try:
            fh = open(lock_path, "a+b")
        except OSError:
            fh = None  # can't make a lock file here; go ahead without one
            break
        try:
            _try_lock(fh)
        except OSError as exc:
            busy = exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK, errno.EDEADLK)
            if not busy:
                break  # this folder doesn't do locks
            fh.close()
            fh = None
            if time.monotonic() >= deadline:
                raise TimeoutError("%s is busy: another Insured OS task is saving it." % path.name)
            time.sleep(0.02 + random.random() * 0.03)
            continue
        if _still_there(fh, lock_path):
            locked = True
            break
        # The writer before us removed the file we waited on: start again on the current one.
        _unlock(fh)
        fh.close()
        fh = None
        if time.monotonic() >= deadline:
            raise TimeoutError("%s is busy: another Insured OS task is saving it." % path.name)
    with _held_guard:
        _held_locks[key] = 1
    try:
        yield
    finally:
        with _held_guard:
            _held_locks.pop(key, None)
        if fh is not None:
            if os.name == "nt":
                # Windows can't remove a file that's open, so let go first. If another
                # writer already has it open, the remove is refused and that's fine.
                if locked:
                    _unlock(fh)
                fh.close()
                _remove_quietly(lock_path)
            else:
                # Remove it while still holding it, so a writer that was waiting on this
                # file sees it's gone and starts again on a fresh one.
                _remove_quietly(lock_path)
                if locked:
                    _unlock(fh)
                fh.close()


def mount_root() -> Path:
    """Where Cowork mounts the agent's connected folders (~/mnt)."""
    return _home() / MOUNT_DIR_NAME


def has_marker(folder) -> bool:
    """True if folder has a settings.json that Insured OS wrote.

    We accept the "insured_os" marker or a "data_version" key, so folders
    made before the marker existed still count.
    """
    sp = Path(folder) / SETTINGS_FILE_NAME
    try:
        if not sp.is_file():
            return False
        data = json.loads(sp.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and (MARKER_KEY in data or "data_version" in data)


def looks_like_data_folder(folder) -> bool:
    """True if folder is an Insured OS data folder: settings.json from
    Insured OS (has_marker) and a logs folder. A settings.json alone isn't
    enough, so a stray one in a parent folder never makes that parent count."""
    try:
        return has_marker(folder) and (Path(folder) / "logs").is_dir()
    except OSError:
        return False


def settings_damaged(folder) -> bool:
    """True when folder is an Insured OS data folder whose settings.json is
    damaged: the file is there but won't read as a settings object (cut off
    by a crash, a Drive conflict, a bad hand edit), and logs/opt-outs.csv is
    there too, so it's clearly the agent's folder. Such a folder is found
    and held with one plain message, never treated as "not set up"."""
    folder = Path(folder)
    sp = folder / SETTINGS_FILE_NAME
    try:
        if not sp.is_file() or not (folder / "logs" / "opt-outs.csv").is_file():
            return False
        try:
            data = json.loads(sp.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            return True
        return not isinstance(data, dict)
    except OSError:
        return False


SETTINGS_DAMAGED = (
    "Your settings.json is damaged, so I held this. Ask me to fix it; your clients and logs are fine.")


def _subfolders(folder: Path) -> List[Path]:
    try:
        return sorted(p for p in folder.iterdir() if not p.name.startswith(".") and p.is_dir())
    except OSError:
        return []


def _is_scratch(folder: Path) -> bool:
    return folder.name.lower() in COWORK_SCRATCH_NAMES


def _walk_mounts(test) -> List[Path]:
    """Folders under ~/mnt that pass test: ~/mnt/*, ~/mnt/*/* and
    ~/mnt/*/<My Drive>/*. Cowork's scratch folders are left out."""
    root = mount_root()
    if not root.is_dir():
        return []
    found: List[Path] = []
    for top in _subfolders(root):
        if _is_scratch(top):
            continue
        if test(top):
            found.append(top)
        for inner in _subfolders(top):
            if test(inner):
                found.append(inner)
            elif inner.name in MY_DRIVE_NAMES:
                for deeper in _subfolders(inner):
                    if test(deeper):
                        found.append(deeper)
    return found


def cowork_candidates() -> List[Path]:
    """Insured OS data folders found in Cowork connected folders.

    Looks at ~/mnt/* (a connected folder that is the data folder), ~/mnt/*/*
    (a data folder inside a connected folder) and ~/mnt/*/<My Drive>/* (a
    whole Google Drive connected). A folder inside a matching folder is
    found too, so a data folder in a data folder counts as two. Cowork's own
    scratch folders (outputs, uploads) are left out. Nothing deeper, so the
    search stays quick. Empty when ~/mnt doesn't exist.
    """
    return _walk_mounts(looks_like_data_folder)


def damaged_candidates() -> List[Path]:
    """Data folders in the same Cowork spots whose settings.json is damaged."""
    return _walk_mounts(settings_damaged)


def _deeper_folder(folder: Path) -> bool:
    try:
        return folder.name == DEFAULT_FOLDER_NAME or (folder / "logs" / "opt-outs.csv").is_file()
    except OSError:
        return False


def nested_candidates() -> List[Path]:
    """Insured OS folders one level deeper than cowork_candidates looks (a
    data folder at ~/mnt/My Drive/Work/insured-os-data). They aren't used on
    their own, because the search has to stay quick and certain, but setup
    names them instead of offering to make a second, empty folder."""
    root = mount_root()
    if not root.is_dir():
        return []
    found: List[Path] = []
    for top in _subfolders(root):
        if _is_scratch(top):
            continue
        for inner in _subfolders(top):
            # ~/mnt/<top>/<inner>/<deeper>, or ~/mnt/<top>/My Drive/<x>/<deeper>
            levels = _subfolders(inner) if inner.name in MY_DRIVE_NAMES else [inner]
            for level in levels:
                for deeper in _subfolders(level):
                    if deeper in found:
                        continue
                    if _deeper_folder(deeper):
                        found.append(deeper)
    return found


def resolve_data_folder() -> Tuple[Path, str]:
    """Where the data folder is, or would be, and why.

    Returns (path, source). source is one of:
      "env"          INSURED_OS_DATA is set
      "pointer"      the pointer file names a folder
      "cowork"       exactly one data folder found in a Cowork connected folder
      "cowork-many"  more than one found there; path is the default spot,
                     but find_data_folder() returns None. Use
                     explain_data_folder() for the list and plain words.
      "pointer-broken"  the pointer file is there but damaged; path is the
                     pointer file itself and find_data_folder() returns None
      "settings-damaged"  exactly one data folder found in Cowork, but its
                     settings.json is damaged; path is that folder and
                     find_data_folder() returns None (sends are held with
                     SETTINGS_DAMAGED until it's repaired)
      "desktop"      the Insured OS folder on the Desktop (D45)
      "local-many"   both Desktop/Insured OS and the old home-folder default
                     hold an Insured OS folder (either one's settings.json
                     may be damaged) and nothing says which; path is the
                     default spot, but find_data_folder() returns None
      "default"      nothing else applies
    The path may not exist yet.
    """
    env = os.environ.get(DATA_ENV, "")
    if env.strip():
        return _expand(env), SOURCE_ENV
    state, pointed = pointer_state()
    if state == "ok" and pointed is not None:
        return pointed, SOURCE_POINTER
    if state == "broken":
        return pointer_file(), SOURCE_POINTER_BROKEN
    found = cowork_candidates()
    damaged = damaged_candidates()
    if len(found) + len(damaged) > 1:
        return default_data_folder(), SOURCE_COWORK_MANY
    if len(found) == 1:
        return found[0], SOURCE_COWORK
    if len(damaged) == 1:
        return damaged[0], SOURCE_SETTINGS_DAMAGED
    desktop = desktop_candidate()
    if desktop is not None:
        default = default_data_folder()
        # The old home-folder default counts as a second folder whether its
        # settings.json reads fine or is damaged (D30): either way it's the
        # agent's folder with its own opt-out list, so nothing is picked.
        if not _same_folder(default, desktop) and (looks_like_data_folder(default)
                                                   or settings_damaged(default)):
            return default, SOURCE_LOCAL_MANY
        if settings_damaged(desktop):
            return desktop, SOURCE_SETTINGS_DAMAGED
        return desktop, SOURCE_DESKTOP
    return default_data_folder(), SOURCE_DEFAULT


def desktop_candidate() -> Optional[Path]:
    """Desktop/Insured OS when it holds an Insured OS folder (D45), else None.

    Its settings.json may be damaged; the caller checks. Any error looking
    for the Desktop counts as no Desktop folder, so the old default still
    works on a computer where the Desktop can't be worked out.
    """
    try:
        from . import data_folder  # here, not at the top: data_folder imports this module
        folder = data_folder.desktop_data_folder(home=_home())
        if looks_like_data_folder(folder) or settings_damaged(folder):
            return folder
    except Exception:
        return None
    return None


def _same_folder(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def explain_data_folder() -> Dict[str, object]:
    """resolve_data_folder() plus the facts behind it, in plain words.

    {"path": str, "source": str, "exists": bool, "candidates": [str], "message": str}
    candidates lists the Cowork matches when there is more than one.
    """
    path, source = resolve_data_folder()
    candidates: List[str] = []
    if source == SOURCE_LOCAL_MANY:
        desktop = desktop_candidate()
        candidates = [str(p) for p in ([desktop] if desktop else []) + [default_data_folder()]]
        message = ("I found two Insured OS folders on this computer, one on your Desktop and one in your home "
                   "folder, so I didn't pick one. Tell me which one you use and I'll remember it.")
    elif source == SOURCE_COWORK_MANY:
        candidates = [str(p) for p in cowork_candidates() + damaged_candidates()]
        message = ("I found more than one Insured OS folder in your connected folders, so I didn't pick one. "
                   "Connect only the one you use, or tell me which one it is.")
    elif source == SOURCE_POINTER_BROKEN:
        message = POINTER_BROKEN
    elif source == SOURCE_SETTINGS_DAMAGED:
        message = ("Your Insured OS folder is at %s, but its settings.json is damaged. Ask Claude to fix it; "
                   "your clients and logs are fine." % path)
    elif source == SOURCE_ENV:
        message = "Using the folder set in INSURED_OS_DATA."
    elif source == SOURCE_POINTER:
        message = "Using the folder setup saved in the pointer file."
    elif source == SOURCE_COWORK:
        message = "Using the Insured OS folder found in your connected folders."
    elif source == SOURCE_DESKTOP:
        message = "Using the Insured OS folder on your Desktop."
    else:
        message = "Using the usual spot in your home folder."
    unusable = source in (SOURCE_COWORK_MANY, SOURCE_LOCAL_MANY, SOURCE_POINTER_BROKEN, SOURCE_SETTINGS_DAMAGED)
    exists = not unusable and path.is_dir()
    if not unusable and not exists:
        message += " It isn't there yet. Setup can make it."
    return {"path": str(path), "source": source, "exists": exists,
            "candidates": candidates, "message": message}


def find_data_folder() -> Optional[Path]:
    """The agent's data folder if it exists, else None.

    None also when Cowork shows more than one Insured OS folder, because
    guessing could mean reading the wrong opt-out list.
    """
    path, source = resolve_data_folder()
    if source in (SOURCE_COWORK_MANY, SOURCE_LOCAL_MANY, SOURCE_POINTER_BROKEN, SOURCE_SETTINGS_DAMAGED):
        return None
    return path if path.is_dir() else None


POINTER_BROKEN = (
    "The file that tells Insured OS where your folder is (~/.insured-os/config.json) is damaged, "
    "so I won't guess which folder holds your opt-outs. Say 'run a system check', and I'll point it at "
    "your folder again.")

MANY_FOR_HOOKS = (
    "I found two or more Insured OS folders and won't guess which one holds your opt-outs, so I "
    "held this. Tell me which folder is yours and I'll remember it for this session, or rename "
    "or move the one you don't use. Then try again.")


def missing_folder_message() -> Optional[str]:
    """Plain words for a safety hook when find_data_folder() is None, or None
    when the folder is found. Tells "more than one folder" and "damaged
    pointer" apart from "not set up yet", so an agent who is set up isn't
    told to run setup from scratch."""
    path, source = resolve_data_folder()
    if source in MANY_SOURCES:
        return MANY_FOR_HOOKS
    if source == SOURCE_POINTER_BROKEN:
        return POINTER_BROKEN
    if source == SOURCE_SETTINGS_DAMAGED:
        return SETTINGS_DAMAGED
    if path.is_dir():
        return None
    if source in (SOURCE_ENV, SOURCE_POINTER):
        return ("Your Insured OS folder isn't where setup saved it (%s). If you moved or renamed it, "
                "say 'run a system check' so I can find it again." % path)
    return ("Insured OS isn't set up yet, so I can't check this. Say 'set up Insured OS' first.")


def is_inside_plugin(path) -> bool:
    """True if path is the plugin folder or anywhere inside it."""
    try:
        target = Path(path).expanduser().resolve()
    except OSError:
        return False
    root = plugin_root()
    return target == root or root in target.parents


def google_drive_candidates(home: Optional[PurePath] = None, system: Optional[str] = None,
                            drive_letters: str = "GHIJKLMNOPQRSTUVWXYZDEF") -> List[PurePath]:
    """Usual Google Drive for desktop "My Drive" locations, most likely first.

    Pure paths only; nothing here touches the disk.
    """
    system = system or platform.system()
    out: List[PurePath] = []
    if system == "Windows":
        home_w = PureWindowsPath(str(home)) if home is not None else PureWindowsPath(
            os.environ.get("USERPROFILE") or str(_home()))
        # Drive for desktop mounts a virtual drive, G: by default.
        for letter in drive_letters:
            for name in MY_DRIVE_NAMES:
                out.append(PureWindowsPath(letter + ":\\") / name)
        for name in MY_DRIVE_NAMES:
            out.append(home_w / "Google Drive" / name)
            out.append(home_w / name)
        out.append(home_w / "Google Drive")  # older Backup and Sync
        return out

    home_p = PurePosixPath(str(home)) if home is not None else PurePosixPath(str(_home()))
    if system == "Darwin":
        # ~/Library/CloudStorage/GoogleDrive-<email>/My Drive is found by globbing
        # in guess_google_drive_folder(); listed here as a pattern.
        for name in MY_DRIVE_NAMES:
            out.append(home_p / "Library" / "CloudStorage" / "GoogleDrive-*" / name)
        for name in MY_DRIVE_NAMES:
            out.append(home_p / "Google Drive" / name)
        out.append(home_p / "Google Drive")
        return out

    # Linux and anything else. No official client, so check the folders
    # people usually mount Drive into, plus Windows drives seen from WSL.
    for name in MY_DRIVE_NAMES:
        out.append(home_p / "Google Drive" / name)
    for folder in ("Google Drive", "GoogleDrive", "google-drive", "googledrive", "gdrive", "My Drive"):
        out.append(home_p / folder)
    for letter in drive_letters.lower():
        out.append(PurePosixPath("/mnt") / letter / "My Drive")
    return out


def guess_google_drive_folder(home: Optional[PurePath] = None, system: Optional[str] = None) -> Optional[Path]:
    """The agent's Google Drive "My Drive" folder if we can find it, else None."""
    for candidate in google_drive_candidates(home=home, system=system):
        text = str(candidate)
        if "*" in text:
            parent = Path(str(candidate.parent.parent))
            if not parent.is_dir():
                continue
            pattern = candidate.parent.name
            try:
                matches = sorted(parent.glob(pattern))
            except OSError:
                continue
            for match in matches:
                hit = match / candidate.name
                if hit.is_dir():
                    return hit
            continue
        try:
            path = Path(text)
            if path.is_dir():
                return path
        except OSError:
            continue
    return None


# Folders Cowork mounts for its own use, not the agent's.
COWORK_SCRATCH_NAMES = ("outputs", "uploads")


def connected_folders() -> List[Path]:
    """The agent's Cowork connected folders (~/mnt/*), scratch folders left out."""
    root = mount_root()
    if not root.is_dir():
        return []
    return [p for p in _subfolders(root) if p.name.lower() not in COWORK_SCRATCH_NAMES]


SURFACE_COWORK = "cowork"
SURFACE_CLAUDE_CODE = "claude-code"
SURFACE_CHAT = "chat"
SURFACE_UNKNOWN = "unknown"
SURFACES = (SURFACE_COWORK, SURFACE_CLAUDE_CODE, SURFACE_CHAT)


def _cowork_signals() -> bool:
    """Signs that only Cowork's workspace shows: its session home folder
    (/sessions/...), its own scratch folders under ~/mnt (outputs, uploads),
    or an entry point that names Cowork."""
    if "cowork" in os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").lower():
        return True
    try:
        home = str(_home())
    except Exception:  # noqa: BLE001
        home = ""
    if home.startswith("/sessions/"):
        return True
    root = mount_root()
    return any((root / name).is_dir() for name in COWORK_SCRATCH_NAMES)


def detect_surface(surface: Optional[str] = None, system: Optional[str] = None) -> str:
    """Where Insured OS is running: "cowork", "claude-code", "chat" or "unknown".

    The one detection every script uses (ios_doctor.py and ios_init.py both
    call this), so they never disagree. A hint only, never a hard fact.

    surface: what the caller knows (from --surface). When given, it wins.
    Then INSURED_OS_SURFACE, for the rare computer where the guess is wrong.
    system: platform.system() override, for tests.

    The guess, on Linux with a ~/mnt folder: Cowork when its own signs are
    there (session home, scratch folders, entry point). A plain ~/mnt (plenty
    of Linux users keep drives there) counts as Cowork only when CLAUDECODE
    isn't set. Otherwise CLAUDECODE=1 (Claude Code sets it in the shells it
    starts) is Claude Code. Anything else is "unknown".
    """
    if surface:
        return surface
    forced = os.environ.get(SURFACE_ENV, "").strip().lower()
    if forced in SURFACES:
        return forced
    system = system or platform.system()
    claude_code = os.environ.get("CLAUDECODE") == "1"
    if system == "Linux" and mount_root().is_dir():
        if _cowork_signals() or not claude_code:
            return SURFACE_COWORK
    if claude_code:
        return SURFACE_CLAUDE_CODE
    return SURFACE_UNKNOWN


def is_cowork(surface: Optional[str] = None) -> bool:
    """True when we're running in Cowork's own Linux workspace.

    surface: what the caller knows ("cowork", "claude-code", "chat"), or
    None to guess with detect_surface().
    """
    return detect_surface(surface) == SURFACE_COWORK


# Windows names its time zones its own way. The US ones agents work in, as IANA names.
_WINDOWS_ZONES = {
    "eastern standard time": "America/New_York", "eastern daylight time": "America/New_York",
    "us eastern standard time": "America/Indiana/Indianapolis",
    "central standard time": "America/Chicago", "central daylight time": "America/Chicago",
    "mountain standard time": "America/Denver", "mountain daylight time": "America/Denver",
    "us mountain standard time": "America/Phoenix",
    "pacific standard time": "America/Los_Angeles", "pacific daylight time": "America/Los_Angeles",
    "alaskan standard time": "America/Anchorage", "alaskan daylight time": "America/Anchorage",
    "hawaiian standard time": "Pacific/Honolulu",
    "atlantic standard time": "America/Puerto_Rico", "sa western standard time": "America/Puerto_Rico",
}
_IANA = re.compile(r"^[A-Z][A-Za-z_+-]*(?:/[A-Za-z0-9_+-]+){1,2}$")


def detected_time_zone(surface: Optional[str] = None, system: Optional[str] = None,
                       env: Optional[Dict[str, str]] = None, localtime: Optional[Path] = None) -> str:
    """This computer's time zone as an IANA name (America/New_York), or "" when it can't tell.

    Always "" in Claude's desktop app workspace: that workspace's clock isn't the agent's (F14). On the
    agent's own computer: TZ when it holds an IANA name, then where /etc/localtime points (Mac and Linux),
    then Windows' own zone name for the US zones. It's a suggestion for the agent to confirm, never saved
    on its own. system, env and localtime are for tests.
    """
    if detect_surface(surface, system=system) == SURFACE_COWORK:
        return ""
    env = os.environ if env is None else env
    tz = (env.get("TZ") or "").strip().lstrip(":")
    if _IANA.match(tz):
        return tz
    system = system or platform.system()
    if system == "Windows":
        try:
            name = time.tzname[0]
        except (AttributeError, IndexError):
            name = ""
        return _WINDOWS_ZONES.get(str(name).strip().lower(), "")
    link = localtime or Path("/etc/localtime")
    try:
        target = os.path.realpath(str(link))
    except OSError:
        return ""
    marker = "zoneinfo/"
    if marker not in target:
        return ""
    name = target.split(marker, 1)[1]
    for prefix in ("posix/", "right/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name if _IANA.match(name) else ""


def inside_connected_folder(path) -> bool:
    """True if path is inside one of the agent's Cowork connected folders
    (~/mnt/<name>/...), or is one. Cowork's own scratch folders don't count."""
    try:
        target = Path(path).expanduser().resolve()
        root = mount_root().resolve()
    except OSError:
        return False
    if root not in target.parents:
        return False
    top = target.relative_to(root).parts[0]
    return top.lower() not in COWORK_SCRATCH_NAMES


def in_cowork_own_space(path, surface: Optional[str] = None) -> bool:
    """True when path would sit in the Cowork workspace's own space: its home
    folder, outside every connected folder. That space starts fresh each
    session, so a data folder there would be lost. Always False outside Cowork,
    and for paths outside the home folder (a temporary test folder, say)."""
    if not is_cowork(surface):
        return False
    try:
        target = Path(path).expanduser().resolve()
        home = _home().resolve()
    except OSError:
        return False
    if target != home and home not in target.parents:
        return False
    return not inside_connected_folder(target)


COWORK_CONNECT_FIRST = (
    "You're in Claude's desktop app, and no folder is connected yet, so there's nowhere safe to put your "
    "Insured OS folder. Claude's own workspace is wiped after each session. Connect a folder first: "
    "make a new folder called Insured OS on your Desktop (or anywhere you like, such as your "
    "Google Drive folder) and connect it, clicking Allow. Insured OS finds that folder on its own "
    "whenever it's connected. Nothing to type. If a new task ever asks for it, connect the "
    "same folder again.")

COWORK_MANY_FOUND = (
    "I found more than one Insured OS folder in your connected folders, so I didn't pick one. "
    "Which one do you use? Tell me, or connect only that one next time.")

COWORK_PICK_ONE = (
    "You have more than one folder connected, and none of them is an Insured OS folder yet. "
    "Tell me which one to use, ideally one inside your Google Drive folder.")


def suggest_data_folder_info(surface: Optional[str] = None) -> Dict[str, object]:
    """Where setup should suggest creating the data folder, with plain words.

    {"path": str or None, "message": str}

    Outside Cowork: inside Google Drive's "My Drive" when we can find it (so
    it backs up), else ~/insured-os-data.

    In Cowork: only ever a connected folder, never the workspace's own space.
    One connected folder: that folder if it's already the data folder or
    is named insured-os-data, else insured-os-data inside it. None
    connected: no path, and a message asking the agent to connect one first.
    More than one: the one named insured-os-data if there's exactly one such,
    else no path and a message asking which. More than one Insured OS folder
    already there: never a path, only a message asking which one, because
    picking the wrong one could miss an opt-out.
    """
    if is_cowork(surface):
        connected = connected_folders()
        found = cowork_candidates()
        damaged = damaged_candidates()
        if len(found) + len(damaged) > 1:
            return {"path": None, "message": COWORK_MANY_FOUND}
        if len(found) == 1:
            return {"path": str(found[0]),
                    "message": "Your Insured OS folder is already connected: %s" % found[0]}
        if len(damaged) == 1:
            return {"path": None,
                    "message": "Your Insured OS folder is already connected (%s), but its settings.json is "
                               "damaged. Don't make a new folder. Ask Claude to repair it: your clients and "
                               "logs are fine." % damaged[0]}
        nested = nested_candidates()
        if nested:
            return {"path": None,
                    "message": "I found an Insured OS folder at %s. It's one level deeper than I look, so "
                               "connect that folder itself in Claude's desktop app (not a new one), then try again."
                               % nested[0]}
        if not connected:
            return {"path": None, "message": COWORK_CONNECT_FIRST}
        if len(connected) == 1:
            only = connected[0]
            if only.name == DEFAULT_FOLDER_NAME or looks_like_data_folder(only):
                return {"path": str(only), "message": "I'll use the folder you connected: %s" % only}
            my_drive = _my_drive_inside(only)
            if my_drive is not None:
                # A whole Google Drive is connected. Its root isn't synced the
                # same way (and may not take new folders), so use My Drive.
                return {"path": str(my_drive / DEFAULT_FOLDER_NAME),
                        "message": "I'll make an insured-os-data folder inside My Drive in the Google Drive "
                                   "you connected, so it backs up."}
            return {"path": str(only / DEFAULT_FOLDER_NAME),
                    "message": "I'll make an insured-os-data folder inside the folder you connected."}
        named = [c for c in connected if c.name == DEFAULT_FOLDER_NAME]
        if len(named) == 1:
            return {"path": str(named[0]), "message": "I'll use your connected insured-os-data folder."}
        return {"path": None, "message": COWORK_PICK_ONE}
    drive = guess_google_drive_folder()
    if drive is not None:
        return {"path": str(drive / DEFAULT_FOLDER_NAME),
                "message": "Inside your Google Drive folder, so it backs up on its own."}
    return {"path": str(default_data_folder()),
            "message": "In your home folder. Google Drive for desktop isn't set up here, "
                       "so setup will offer another way to back it up."}


def _my_drive_inside(folder: Path) -> Optional[Path]:
    """The "My Drive" folder inside a connected Google Drive root, or None."""
    for name in MY_DRIVE_NAMES:
        candidate = folder / name
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def suggest_data_folder(surface: Optional[str] = None) -> Optional[Path]:
    """The suggested spot from suggest_data_folder_info(), as a Path, or None
    in Cowork when no suitable connected folder exists yet."""
    path = suggest_data_folder_info(surface)["path"]
    return Path(path) if path else None
