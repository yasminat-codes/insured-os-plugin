"""System check for Insured OS.

Looks at the computer and says, in plain words, what is ready and what isn't.
It never installs anything. When something is missing it hands back the exact
command for this computer, so Claude can run it with the agent's okay.

Standard library only. Written to run on Python 3.6 and newer so it can still
explain the problem when the Python it finds is too old (Insured OS needs 3.9+).
"""

import json
import os
import platform
import shutil
import sys
import uuid
from pathlib import Path

MIN_PYTHON = (3, 9)
MIN_FREE_BYTES = 500 * 1024 * 1024  # 500 MB is plenty for a data folder plus backups

PYTHON_DOWNLOAD_URL = "https://www.python.org/downloads/"
# Claude's desktop app runs tasks in its own Linux workspace, but sync apps
# (OneDrive, iCloud, Google Drive, Dropbox) run on the agent's own computer, so
# the advice can't be about this machine. Words the agent reads there say
# "Claude's workspace" and "Claude's desktop app", never "Cowork" (F5). Backup uses whatever they already have, or a plugin backup,
# or "not now" (D45, D46): never an install, and Google Drive is never required.
COWORK_DRIVE_FIX = (
    "Nothing to install. Connect your Insured OS folder, on your Desktop or wherever you keep it. "
    "Setup then suggests where to keep it: iCloud Drive on a Mac or OneDrive on Windows (Google Drive, "
    "Dropbox or another sync app you already use is fine too), plus dated copies on a schedule you pick, "
    "or you can say not now.")
# How Claude creates the data folder. Paths after scripts/run are relative to the plugin root.
INIT_COMMAND = 'sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/cli/ios_init.py'

# ---------------------------------------------------------------------------
# Data folder lookup. paths.py is written by another part of the build. If it
# is missing or broken, fall back to the same rules from the build contract so
# the system check still runs.
# ---------------------------------------------------------------------------
try:
    from insured_os.paths import find_data_folder, guess_google_drive_folder  # type: ignore
    PATHS_SOURCE = "insured_os.paths"
except Exception:  # pragma: no cover - exercised only when paths.py is absent
    PATHS_SOURCE = "doctor fallback"

    def resolve_data_folder():
        env = os.environ.get("INSURED_OS_DATA", "").strip()
        if env:
            return Path(env).expanduser(), "env"
        return Path.home() / "insured-os-data", "default"

    def find_data_folder():
        """Env var, then pointer file, then ~/insured-os-data. None if nothing exists."""
        env = os.environ.get("INSURED_OS_DATA", "").strip()
        if env:
            p = Path(env).expanduser()
            return p if p.is_dir() else None
        pointer = Path.home() / ".insured-os" / "config.json"
        if pointer.is_file():
            try:
                data = json.loads(pointer.read_text(encoding="utf-8"))
                folder = str(data.get("data_folder", "")).strip()
                if folder:
                    p = Path(folder).expanduser()
                    return p if p.is_dir() else None
            except (OSError, ValueError):
                pass
        default = Path.home() / "insured-os-data"
        return default if default.is_dir() else None

    def guess_google_drive_folder():
        """Check the usual Google Drive for desktop spots. None if not found."""
        home = Path.home()
        candidates = []
        system = platform.system()
        if system == "Darwin":
            cloud = home / "Library" / "CloudStorage"
            if cloud.is_dir():
                for child in sorted(cloud.iterdir()):
                    if child.name.startswith("GoogleDrive"):
                        candidates.append(child / "My Drive")
                        candidates.append(child)
            candidates.append(home / "Google Drive" / "My Drive")
            candidates.append(home / "Google Drive")
        elif system == "Windows":
            for letter in "GHIJKLMNOPQRSTUVWXYZ":
                candidates.append(Path(letter + ":\\") / "My Drive")
            candidates.append(home / "Google Drive" / "My Drive")
            candidates.append(home / "Google Drive")
            candidates.append(home / "My Drive")
        else:
            candidates.append(home / "Google Drive")
            candidates.append(home / "GoogleDrive")
        for c in candidates:
            try:
                if c.is_dir():
                    return c
            except OSError:
                continue
        return None


if PATHS_SOURCE == "insured_os.paths":
    try:
        from insured_os.paths import resolve_data_folder  # type: ignore
    except Exception:  # pragma: no cover
        def resolve_data_folder():
            return Path.home() / "insured-os-data", "default"

try:
    from insured_os.paths import suggest_data_folder_info  # type: ignore
except Exception:  # pragma: no cover - only when paths.py is absent or old
    def suggest_data_folder_info(surface=None):
        return {"path": None, "message": ""}

try:
    from insured_os.paths import detect_surface as _paths_detect_surface  # type: ignore
except Exception:  # pragma: no cover - only when paths.py is absent or old
    _paths_detect_surface = None

try:
    from insured_os.data_folder import folder_choices as _folder_choices  # type: ignore
except Exception:  # pragma: no cover - only when the package is damaged
    _folder_choices = None


def suggested_new_folder():
    """Where a new data folder goes: the first choice ios_init.py --suggest offers (Desktop/Insured OS when
    there's a Desktop), so the system check and the folder suggestion always agree (F4). None if unknown."""
    try:
        if _folder_choices is not None:
            choices = _folder_choices(suggest_data_folder_info())
            if choices:
                return Path(choices[0]["path"])
        path = suggest_data_folder_info().get("path")
        return Path(path) if path else None
    except Exception:  # noqa: BLE001
        return None


try:
    from insured_os.paths import explain_data_folder  # type: ignore
except Exception:  # pragma: no cover - only when paths.py is absent or old
    def explain_data_folder():
        path, source = resolve_data_folder()
        return {"path": str(path), "source": source, "exists": Path(path).is_dir(),
                "candidates": [], "message": ""}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def os_name():
    """Return 'macos', 'windows', 'linux' or 'other'."""
    system = platform.system()
    if system == "Darwin":
        return "macos"
    if system == "Windows":
        return "windows"
    if system == "Linux":
        return "linux"
    return "other"


def os_label(name):
    if name == "macos":
        ver = platform.mac_ver()[0]
        return "macOS " + ver if ver else "macOS"
    if name == "windows":
        return "Windows " + platform.release()
    if name == "linux":
        distro = linux_distro_name()
        return distro or "Linux"
    return platform.system() or "an unknown system"


def linux_distro_name():
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""


_SYSTEM_FOR_NAME = {"linux": "Linux", "macos": "Darwin", "windows": "Windows"}


def detect_surface(name=None):
    """Best guess at where we're running. A hint only, never a hard fact.

    Uses paths.detect_surface, the same function ios_init.py uses, so the
    system check and the folder suggestion never disagree. name is the
    os_name() value; it only matters in tests that pretend to be another OS.
    """
    system = _SYSTEM_FOR_NAME.get(name) if name else None
    if _paths_detect_surface is not None:
        return _paths_detect_surface(system=system)
    # paths.py missing: the same rules, kept here so the check still runs.
    system = system or platform.system()
    if system == "Linux" and (Path.home() / "mnt").is_dir():
        return "cowork"
    if os.environ.get("CLAUDECODE") == "1":
        return "claude-code"
    return "unknown"


def which(cmd):
    return shutil.which(cmd)


def is_windows_store_alias(path):
    """True when the path is the Microsoft Store stub that opens the Store instead of Python."""
    if not path:
        return False
    return "windowsapps" in str(path).lower()


def linux_package_manager():
    for pm in ("apt-get", "dnf", "yum", "pacman", "zypper", "apk"):
        if which(pm):
            return pm
    return ""


def python_install(name, has_brew=False, has_winget=False, pm=""):
    """Return (command, plain words) to install Python 3.9+ on this computer."""
    if name == "macos":
        if has_brew:
            return ("brew install python@3.12",
                    "Claude can run this for you. It installs Python 3.12 with Homebrew.")
        return ("xcode-select --install",
                "Claude can start this for you. A box pops up: click Install, then Agree. "
                "It takes 5 to 15 minutes and gives your Mac Python 3.9 or newer.")
    if name == "windows":
        if has_winget:
            return ("winget install -e --id Python.Python.3.12 --scope user "
                    "--accept-package-agreements --accept-source-agreements",
                    "Claude can run this for you. It installs Python just for your user, "
                    "so Windows shouldn't ask for an admin password. Close and reopen "
                    "Claude afterwards so it can find Python.")
        return ("",
                "Download Python from " + PYTHON_DOWNLOAD_URL + " and run the installer. "
                "On the first screen, tick 'Add python.exe to PATH', then click Install Now.")
    if name == "linux":
        cmds = {
            "apt-get": "sudo apt-get update && sudo apt-get install -y python3",
            "dnf": "sudo dnf install -y python3",
            "yum": "sudo yum install -y python3",
            "pacman": "sudo pacman -S --noconfirm python",
            "zypper": "sudo zypper install -y python3",
            "apk": "sudo apk add python3",
        }
        cmd = cmds.get(pm, "")
        if cmd:
            return (cmd,
                    "This needs your computer password. If Claude can't run it, "
                    "open a terminal, paste it in, and type your password when asked.")
        return ("", "Install Python 3.9 or newer with your system's software app.")
    return ("", "Install Python 3.9 or newer from " + PYTHON_DOWNLOAD_URL)


def check(cid, ok, message, fix="", command="", required=False):
    return {
        "id": cid,
        "ok": bool(ok),
        "message": message,
        "fix": fix if not ok else "",
        "command": command if not ok else "",
        "required": bool(required),
    }


WRITE_PROBE = ".insured-os-write-test"


def can_write(folder):
    """Check Claude can save a file here. Returns (ok, reason).

    Writes a small file with one fixed name, overwriting it each time, and
    reads it back. The answer never depends on deleting anything, because
    Cowork can switch deleting off in connected folders, and a check that
    needed to delete would fail there for a folder that's perfectly usable.
    It does try to tidy the file away afterwards; where that's refused, the
    one small file stays and the next check reuses it.
    """
    probe = Path(folder) / WRITE_PROBE
    stamp = "Insured OS checks it can save files here. Safe to delete. " + uuid.uuid4().hex + "\n"
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write(stamp)
        with open(probe, "r", encoding="utf-8") as fh:
            if fh.read() != stamp:
                return False, "the test file didn't save correctly"
    except OSError as exc:
        return False, str(exc)
    try:
        probe.unlink()
    except OSError:
        pass  # deleting is switched off here; the one small file stays, and that's fine
    return True, ""


def sh_install(name, has_winget=False):
    """(command, plain words) to get sh, which runs the safety hooks."""
    if name == "windows":
        if has_winget:
            return ("winget install -e --id Git.Git --accept-package-agreements --accept-source-agreements",
                    "Claude can run this for you. It installs Git for Windows, which brings Git Bash. "
                    "Claude Code runs the Insured OS safety checks through Git Bash. Close and reopen "
                    "Claude afterwards.")
        return ("", "Download Git for Windows from https://git-scm.com/download/win and install it with "
                    "the usual choices. It brings Git Bash, which Claude Code uses to run the Insured OS "
                    "safety checks. Close and reopen Claude afterwards.")
    return ("", "Your computer is missing its standard shell (sh). Ask whoever looks after your "
                "computer to put it back, or reinstall the system's command line tools.")


def apple_tools_missing():
    """True on a Mac without Apple's command line tools (xcode-select -p fails).
    Then /usr/bin/git and /usr/bin/python3 are only stand-ins that pop up
    Apple's installer, the same rule the launcher (scripts/run) follows."""
    if platform.system() != "Darwin":
        return False
    tool = which("xcode-select") or "/usr/bin/xcode-select"
    try:
        import subprocess
        rc = subprocess.call([tool, "-p"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, timeout=10)
    except Exception:  # noqa: BLE001  can't tell: assume the tools are there
        return False
    return rc != 0


def real_git(name):
    """Path to a git that really runs, or None. On a Mac without Apple's
    tools, /usr/bin/git is the pop-up stand-in, so it doesn't count."""
    path = which("git")
    if not path:
        return None
    if name == "macos" and str(path).startswith("/usr/bin/") and apple_tools_missing():
        return None
    return path


def nearest_existing(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def human_bytes(n):
    gb = n / (1024 ** 3)
    if gb >= 1:
        return "{:.1f} GB".format(gb)
    return "{:.0f} MB".format(n / (1024 ** 2))


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------

def run_checks(data_folder=None, surface=None, version_info=None):
    """Run every check and return the report dict.

    data_folder: check this folder instead of looking it up (useful during setup
    when the agent has picked a spot that isn't saved yet).
    surface: 'cowork', 'claude-code', 'chat' or None to guess.
    version_info: override Python version, for tests.
    """
    name = os_name()
    surface = surface or detect_surface(name)
    vi = tuple(version_info or sys.version_info[:3])
    py_text = ".".join(str(x) for x in vi[:3])

    has_brew = bool(which("brew"))
    has_winget = bool(which("winget"))
    has_git = bool(real_git(name))
    pm = linux_package_manager() if name == "linux" else ""

    checks = []

    cowork = surface == "cowork"

    # 1. Python version
    py_cmd, py_words = python_install(name, has_brew, has_winget, pm)
    if cowork:
        py_cmd, py_words = "", ("Claude's workspace needs Python 3.9 or newer for the safety checks. Start a new "
                                "task in Claude's desktop app, and if this keeps happening, tell Insured OS support.")
    py_ok = vi[:2] >= MIN_PYTHON
    checks.append(check(
        "python",
        py_ok,
        "Python " + py_text + " is ready." if py_ok else
        "Python " + py_text + " is too old. Insured OS needs 3.9 or newer for its safety checks.",
        fix=py_words, command=py_cmd, required=True,
    ))

    # 2. Python can be found by name (the safety launcher tries python3, python, py)
    found = []
    for cmd in ("python3", "python", "py"):
        path = which(cmd)
        if path and not (name == "windows" and is_windows_store_alias(path)):
            found.append(cmd)
    store_alias = name == "windows" and any(
        is_windows_store_alias(which(c)) for c in ("python", "python3"))
    if found:
        msg = "The safety checks can start Python with: " + ", ".join(found) + "."
        checks.append(check("python_command", True, msg, required=True))
    else:
        fix = py_words
        if store_alias:
            fix = ("Windows has a shortcut called 'python' that opens the Microsoft Store "
                   "instead of Python. Turn it off: Settings, Apps, Advanced app settings, "
                   "App execution aliases, then switch off 'App Installer python.exe' and "
                   "'App Installer python3.exe'. "
                   "Then install Python if it isn't there yet. " + py_words)
        checks.append(check(
            "python_command", False,
            "Python isn't reachable by name, so the safety checks can't start it.",
            fix=fix, command=py_cmd, required=True,
        ))
    if store_alias and found:
        checks.append(check(
            "windows_store_alias", False,
            "Windows has a 'python' shortcut that opens the Microsoft Store. "
            "Insured OS works around it, but it can confuse other tools.",
            fix="Settings, Apps, Advanced app settings, App execution aliases, then switch "
                "off 'App Installer python.exe' and 'App Installer python3.exe'.",
        ))

    # 3. sh, which runs the safety hooks (hooks.json calls sh scripts/run).
    # On Windows it comes with Git for Windows (Git Bash). Without it a hook
    # can't start, and a hook that can't start doesn't block anything.
    sh_path = which("sh")
    sh_cmd, sh_words = sh_install(name, has_winget)
    if cowork:
        sh_cmd, sh_words = "", ("Claude's workspace is missing its standard shell. Start a new task in Claude's "
                                "desktop app, and if this keeps happening, tell Insured OS support.")
    checks.append(check(
        "sh", bool(sh_path),
        "The safety checks can start (sh is at " + str(sh_path) + ")." if sh_path else
        ("Git Bash isn't installed or Claude can't find it, so the Insured OS safety checks can't start "
         "before a message goes out." if name == "windows" else
         "sh isn't reachable, so the Insured OS safety checks can't start."),
        fix=sh_words, command=sh_cmd, required=True,
    ))

    # 4. Data folder
    planned = None
    source = "given" if data_folder else ""
    candidates = []
    if data_folder:
        folder = Path(data_folder).expanduser()
        folder_exists = folder.is_dir()
    else:
        try:
            folder = find_data_folder()
        except Exception:
            folder = None
        folder_exists = folder is not None and Path(folder).is_dir()
        try:
            info = explain_data_folder()
            source = info.get("source", "")
            candidates = list(info.get("candidates") or [])
        except Exception:
            info = {}
        if not folder_exists:
            planned = suggested_new_folder()
            if planned is None:
                try:
                    planned = resolve_data_folder()[0]
                except Exception:
                    planned = None
    if folder_exists:
        checks.append(check("data_folder", True, "Your data folder is at " + str(folder) + "."))
    elif data_folder:
        checks.append(check(
            "data_folder", False,
            "There's no folder at " + str(folder) + " yet.",
            fix="Setup will create it for you.",
            command=INIT_COMMAND + " --path \"" + str(folder) + "\" --write-pointer",
        ))
    elif source == "cowork-many":
        # Two connected folders look like Insured OS folders. Never guess:
        # the wrong one could miss an opt-out.
        planned = None
        checks.append(check(
            "data_folder", False,
            "More than one Insured OS folder is connected, so I didn't pick one: " +
            ", ".join(candidates) + ".",
            fix="Tell Claude which one you use. Claude saves your answer for this session with "
                "ios_init.py --path \"<that folder>\" --remember. Or rename or move the one you don't use.",
            required=True,
        ))
    elif source == "settings-damaged":
        planned = None
        checks.append(check(
            "data_folder", False,
            "Your Insured OS folder is at " + str(info.get("path")) + ", but its settings.json is damaged, so the "
            "safety checks can't recognise it and hold every send. Your clients and logs are fine.",
            fix="Ask Claude to repair it. It saves the damaged file as settings.json.damaged and writes fresh "
                "settings; your setup steps are asked again, nothing else changes.",
            command=INIT_COMMAND + " --path \"" + str(info.get("path")) + "\" --repair-settings",
            required=True,
        ))
    elif source == "pointer-broken":
        planned = None
        checks.append(check(
            "data_folder", False,
            "The file that tells Insured OS where your folder is (~/.insured-os/config.json) is damaged, "
            "so the safety checks won't guess which folder to read.",
            fix="Tell Claude where your Insured OS folder is, and it will point at it again.",
            command=INIT_COMMAND + " --path \"<your folder>\" --write-pointer",
            required=True,
        ))
    elif surface == "cowork":
        # Claude's desktop app: nothing can be saved until a folder is connected, so this one is required
        # (F5). The workspace's own space is wiped after each session.
        checks.append(check(
            "data_folder", False,
            "No Insured OS folder is connected to Claude's desktop app yet.",
            fix="Connect your Insured OS folder in Claude's desktop app: a folder called Insured OS on your "
                "Desktop, or wherever you keep it (a folder in OneDrive, iCloud, Google Drive or Dropbox is fine "
                "too). Claude asks 'Allow Claude to access this folder?': click Allow. "
                "Claude finds it on its own whenever it's connected. Nothing to type. "
                "No folder yet? Make an empty one called Insured OS on your Desktop and connect it.",
            required=True,
        ))
    else:
        checks.append(check(
            "data_folder", False,
            "Your data folder hasn't been made yet." + (
                " It will go in " + str(planned) + " unless you pick another spot." if planned else ""),
            fix="Setup will create it for you, right after this check.",
            command=INIT_COMMAND + ((" --path \"" + str(planned) + "\"") if planned else "") + " --write-pointer",
        ))

    # 5. Write access (the folder itself, or the spot it will go)
    # In Cowork the workspace's own home folder is wiped after each session, so
    # it's never "the spot it will go". Only a connected folder counts. With no
    # usable connected folder yet, say to connect one first.
    cowork_waiting = False
    if surface == "cowork" and not folder_exists and not data_folder:
        try:
            spot = suggest_data_folder_info("cowork").get("path")
        except Exception:
            spot = None
        if spot and source not in ("cowork-many", "pointer-broken", "settings-damaged"):
            planned = Path(spot)
        else:
            planned = None
            cowork_waiting = True
    target = Path(folder) if folder_exists else (
        Path(folder) if folder else (Path(planned) if planned else Path.home()))
    probe_at = target if folder_exists else nearest_existing(target)
    w_ok, w_reason = (True, "") if cowork_waiting else can_write(probe_at)
    if cowork_waiting:
        # Not a failure: nothing to check yet. Setup connects a folder next.
        if source == "cowork-many":
            msg = ("I'll check Claude can save in your Insured OS folder once you tell me which "
                   "one you use.")
        else:
            msg = ("No folder is connected yet, so there's nothing to check. Connect a folder "
                   "first. Claude's own workspace is wiped after each session, so your data folder "
                   "can't go there. I'll check Claude can save in it once it's connected.")
        checks.append(check("write_access", True, msg, required=True))
    elif w_ok:
        msg = ("Claude can save files in your data folder." if folder_exists else
               "Claude can save files in " + str(probe_at) + ", so the data folder can go there.")
        checks.append(check("write_access", True, msg, required=True))
    else:
        if name == "macos":
            fix = ("Your Mac is blocking access. Open System Settings, Privacy and Security, "
                   "Files and Folders (or Full Disk Access), find Claude, and switch it on. "
                   "Then try again.")
        elif name == "windows":
            fix = ("Windows is blocking access. If you use Controlled folder access, open "
                   "Windows Security, Virus and threat protection, Manage ransomware protection, "
                   "Allow an app through Controlled folder access, and add Claude. Or pick a "
                   "different folder.")
        else:
            fix = "Pick a folder you own, or fix the folder's permissions."
        checks.append(check(
            "write_access", False,
            "Claude can't save files in " + str(probe_at) + ". (" + w_reason + ")",
            fix=fix, required=True,
        ))

    # 6. The safety files themselves: read the way the safety checks read
    # them, so this check can't say "ready" while every send is blocked.
    if folder_exists:
        checks.extend(_safety_file_checks(Path(folder)))

    # 7. Google Drive for desktop: only a tip. Backup uses whatever already
    # syncs the folder, a plugin backup, or "not now" (D46, ios_backup.py), so
    # this line never offers an install and never holds anything up.
    try:
        drive = guess_google_drive_folder()
    except Exception:
        drive = None
    if drive:
        checks.append(check("google_drive", True,
                            "Google Drive for desktop is set up at " + str(drive) + "."))
    elif surface == "cowork":
        checks.append(check(
            "google_drive", False,
            "Claude can't see the sync apps on your Mac or PC from inside Claude's workspace. "
            "That's normal, and you don't need Google Drive.",
            fix=COWORK_DRIVE_FIX,
        ))
    else:
        checks.append(check(
            "google_drive", False,
            "Google Drive for desktop isn't on this computer. That's fine: you don't need it.",
            fix="Nothing to install. Setup checks what already backs your folder up (OneDrive, iCloud, "
                "Google Drive or Dropbox) and, if nothing does, offers a simple backup to a place you pick, "
                "or you can say not now.",
        ))

    # 8. Disk space
    try:
        usage = shutil.disk_usage(str(probe_at))
        free = usage.free
        space_ok = free >= MIN_FREE_BYTES
        checks.append(check(
            "disk_space", space_ok,
            human_bytes(free) + " free. That's plenty." if space_ok else
            "Only " + human_bytes(free) + " free. Insured OS needs about 500 MB to be comfortable.",
            fix="Free up some space: empty the trash or remove large files you don't need.",
        ))
    except OSError:
        checks.append(check("disk_space", False, "Couldn't read free disk space.",
                            fix="Nothing to do unless your disk is nearly full."))

    # 9. Helpful tools (never required)
    checks.append(check(
        "git", has_git,
        "git is installed." if has_git else "git isn't installed. You only need it for the website builder.",
        fix=("brew install git" if name == "macos" and has_brew and not cowork else
             "winget install -e --id Git.Git" if name == "windows" and has_winget and not cowork else
             "Not needed now. The website builder installs it when you get there."),
    ))
    if name == "macos" and not cowork:
        checks.append(check(
            "brew", has_brew,
            "Homebrew is installed, so Claude can install things for you." if has_brew else
            "Homebrew isn't installed. That's fine. Claude uses Apple's own installer instead.",
            fix="Optional. See the Homebrew steps in the system check guide.",
        ))
    if name == "windows" and not cowork:
        checks.append(check(
            "winget", has_winget,
            "winget is installed, so Claude can install things for you." if has_winget else
            "winget isn't available, so you'll install Python with a download instead.",
            fix="Optional. Get 'App Installer' from the Microsoft Store to add winget.",
        ))

    ready = all(c["ok"] for c in checks if c["required"])
    return {
        "os": name,
        "os_label": os_label(name),
        "surface": surface,
        "python": py_text,
        "python_executable": sys.executable,
        "paths_source": PATHS_SOURCE,
        "data_folder": str(folder) if folder else "",
        "data_folder_source": source,
        "checks": checks,
        "ready": ready,
    }


def _safety_file_checks(folder):
    """Required checks for the files the safety checks read.

    A file that's there but can't be read (locked in Excel, damaged first
    line, saved in a format we can't read) is always a NEED, with its own
    fix. A missing safety file is a NEED only in a folder that's already an
    Insured OS folder; in a new or empty folder, setup makes them next.
    """
    try:
        from insured_os import data_folder as df  # type: ignore
        from insured_os import paths as p  # type: ignore
    except Exception:  # pragma: no cover - only when the package is damaged
        return []
    out = []
    try:
        problems = df.safety_problems(folder)
    except Exception as exc:  # noqa: BLE001
        problems = [{"file": "logs/", "message": "I couldn't read your safety files (%s)." % exc.__class__.__name__,
                     "fix": "Close any program that has files in your Insured OS folder open, then try again."}]
    for item in problems:
        out.append(check("safety_file:" + item["file"], False, item["message"], fix=item["fix"], required=True))
    try:
        is_data = p.looks_like_data_folder(folder)
    except Exception:  # noqa: BLE001
        is_data = False
    if is_data:
        flagged = {item["file"] for item in problems}
        missing = [rel for rel in df.CRITICAL if rel not in flagged and not (folder / rel).is_file()]
        if missing:
            out.append(check(
                "safety_files", False,
                "Some files the safety checks need aren't in your folder: " + ", ".join(missing) + ".",
                fix="Claude can put them back without touching your other files.",
                command=INIT_COMMAND + " --path \"" + str(folder) + "\"", required=True))
    if not out:
        out.append(check("safety_files", True,
                         "Your opt-out list, consent log and touch log can be read.", required=True))
    return out


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def format_report(report):
    """A short, friendly plain-text report."""
    lines = []
    lines.append("Insured OS system check")
    if report.get("surface") == "cowork":
        lines.append("Where: Claude's workspace in the desktop app   Python: " + report["python"])
    else:
        lines.append("Computer: " + report["os_label"] + "   Python: " + report["python"])
    lines.append("")
    for c in report["checks"]:
        mark = "OK  " if c["ok"] else ("NEED" if c["required"] else "TIP ")
        lines.append(mark + "  " + c["message"])
        if not c["ok"] and c["fix"]:
            lines.append("      What to do: " + c["fix"])
        if not c["ok"] and c.get("command"):
            lines.append("      Command: " + c["command"])
    lines.append("")
    if report["ready"]:
        lines.append("You're ready. Everything Insured OS needs is in place.")
    else:
        lines.append("Almost there. Fix the NEED lines above and run this again.")
    return "\n".join(lines)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Check this computer is ready for Insured OS.")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--data-folder", "--data-dir", dest="data_folder", default=None,
                        help="check this folder instead of the saved one (--data-dir is the same thing)")
    parser.add_argument("--surface", default=None, choices=["cowork", "claude-code", "chat"],
                        help="where Insured OS is running, if you know")
    parser.add_argument("--repair", action="store_true", help="inspect records or repair safe file problems")
    parser.add_argument("--confirmed", action="store_true", help="apply a repair only after the agent says yes")
    parser.add_argument("--quarantine", help="with --repair, move one record aside only when its stop coverage can stand")
    args = parser.parse_args(argv)
    if args.repair:
        from . import paths, repair, records
        root = Path(args.data_folder).expanduser() if args.data_folder else paths.find_data_folder()
        try:
            if root is None:
                raise ValueError("I couldn't find your Insured OS records folder.")
            report = repair.repair(root, confirmed=args.confirmed, quarantine=args.quarantine)
        except (OSError, ValueError, records.UnreadableFileError) as exc:
            sys.stderr.write(str(exc) + "\n")
            return 2
        if args.json:
            print(json.dumps({"files": report}, ensure_ascii=False))
        elif not report:
            print("I found no file repairs to make.")
        else:
            for issue in report:
                why = f" {issue['reason']}." if issue.get("reason") else ""
                state = "Changed" if issue.get("changed") else "Review"
                print(f"{state} {issue['file']} line {issue['line']}.{why} {issue['fix']}")
        return 0
    report = run_checks(data_folder=args.data_folder, surface=args.surface)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
