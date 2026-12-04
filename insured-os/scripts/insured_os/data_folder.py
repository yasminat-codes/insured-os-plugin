"""Create and check the agent's data folder.

create() builds the whole tree from docs/02-architecture.md plus the
machine files the compliance engine and hooks read. It never overwrites a
file that is already there, so it is safe to run again: it reports what it
created and what it kept.

check() reports anything missing or broken, without changing anything.
"""

import csv
import json
import os
import platform as _platform
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from . import paths, records, settings
from .records import CSV_HEADERS

# Folders inside the data folder.
FOLDERS = (
    "agent",
    "rules",
    "clients",
    "leads",
    "cases",
    "recruits",
    "logs",
    "skill-state",
    "my-skills",
    "drafts",
    "drafts/pending",
)
LATER_FOLDERS = (
    "team", "content", "content/drafts", "content/approved", "money", "scripts",
    "reports", "reports/daily", "reports/weekly",
)

# data folder path -> template file name in insured-os/templates/
SEED_FILES: Dict[str, str] = {
    "README.md": "data-folder-readme.md",
    "agent/profile.md": "agent-profile.md",
    "agent/licenses.md": "licenses.md",
    "agent/carriers.md": "carriers.md",
    "agent/contracts.md": "contracts.md",
    "agent/brand-voice.md": "brand-voice.md",
    "agent/disclaimers.md": "disclaimers.md",
    "rules/compliance-profile.md": "compliance-profile.md",
    "rules/states.md": "states.md",
    "rules/consent-wording.md": "consent-wording.md",
    "rules/approved-templates.md": "approved-templates.md",
    "skill-state/README.md": "skill-state-readme.md",
    "my-skills/README.md": "my-skills-readme.md",
    # One level above pending/, so the README is never mistaken for a draft.
    "drafts/README.md": "drafts-readme.md",
}
LATER_SEED_FILES = {"content/calendar.md": "content-calendar.md"}

# The agent's context files (D47, milestone 1b). Seeded only when the
# template is in the plugin, and never over a file that's already there, so
# an older folder gets them added and keeps everything it has. They aren't
# on check()'s "missing" list: setup fills them in, and a folder without
# them still works.
CONTEXT_SEED_FILES: Dict[str, str] = {
    "agent/business.md": "business.md",
    "agent/brand.md": "brand.md",
    "agent/tools.md": "tools.md",
}

# Older folders have agent/goals.md. New folders don't get it any more
# (agent/business.md replaces it), and an existing one is never touched.
LEGACY_GOALS_FILE = "agent/goals.md"

# The suggested name for a new data folder on the Desktop (D45). Older
# folders keep their name (often insured-os-data) and keep working.
DEFAULT_FOLDER_NAME = "Insured OS"

# CSV files made with just their header row.
CSV_FILES = (
    "leads/open-leads.csv",
    "leads/sources.csv",
    "logs/compliance-log.csv",
    "logs/consent-log.csv",
    "logs/opt-outs.csv",
    "logs/touch-log.csv",
)
LATER_CSV_FILES = ("money/commissions.csv", "money/chargebacks.csv", "money/lead-spend.csv", "money/expenses.csv")

# Empty files.
EMPTY_FILES = ("logs/approvals.jsonl",)

# Files the safety scripts can't work without. check() treats these as
# "must fix"; anything else missing is "should fix".
CRITICAL = (
    "settings.json",
    "rules/compliance-profile.md",
    "logs/consent-log.csv",
    "logs/opt-outs.csv",
    "logs/touch-log.csv",
    "logs/compliance-log.csv",
    "logs/approvals.jsonl",
)

LOCAL_CRM_FOLDER = "crm"
CORE_CRM_TABS = ("Leads", "Households", "People", "Policies", "Pending cases", "Touches")
# Tab -> the product ids that turn it on (decisions 29 to 35): "recruit" is
# Insured Recruit, "hq" is Insured HQ, and "all-access" unlocks every product.
# Core's basic recruit tracker keeps its notes in the recruits/ folder, so it
# works without this tab. The license ids from before the rename ("recruiting",
# "agency-owner", "all-kits") still count, so a folder saved before the rename
# keeps its tabs. They are old license ids, not skill names.
ADDON_CRM_TABS = {
    "Recruits": ("recruit", "all-access", "recruiting", "all-kits"),
    "Agents": ("hq", "all-access", "agency-owner", "all-kits"),
    "Money": ("money",),
}


def templates_dir() -> Path:
    return paths.plugin_root() / "templates"


def _system_name(platform: Optional[str]) -> str:
    """"windows", "darwin" or "linux" (anything else counts as linux)."""
    name = (platform or _platform.system() or "").strip().lower()
    if name.startswith("win") or name in ("nt", "cygwin", "msys"):
        return "windows"
    if name in ("darwin", "mac", "macos", "osx"):
        return "darwin"
    return "linux"


def _windows_registry_desktop() -> Optional[Path]:
    """The Desktop Windows itself uses (Explorer's "User Shell Folders"),
    when it can be read. Only a folder location, never an account file."""
    try:
        import winreg  # type: ignore
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        try:
            value, _kind = winreg.QueryValueEx(key, "Desktop")
        finally:
            winreg.CloseKey(key)
        folder = Path(os.path.expandvars(str(value)))
        return folder if folder.is_dir() else None
    except Exception:  # noqa: BLE001  no registry, no key: fall back to the folder checks
        return None


def _xdg_desktop(home: Path, env: Mapping[str, str]) -> Optional[Path]:
    """XDG_DESKTOP_DIR from the environment, else from user-dirs.dirs."""
    raw = (env.get("XDG_DESKTOP_DIR") or "").strip()
    if not raw:
        config = (env.get("XDG_CONFIG_HOME") or "").strip()
        dirs_file = (Path(config) if config else home / ".config") / "user-dirs.dirs"
        try:
            for line in dirs_file.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r'\s*XDG_DESKTOP_DIR\s*=\s*"?([^"]*)"?\s*$', line)
                if m:
                    raw = m.group(1).strip()
                    break
        except OSError:
            raw = ""
    if not raw:
        return None
    raw = raw.replace("${HOME}", str(home)).replace("$HOME", str(home))
    if raw.startswith("~"):
        raw = str(home) + raw[1:]
    folder = Path(raw)
    return folder if folder.is_absolute() else home / folder


def _is_windows_host() -> bool:
    """True on a real Windows computer. Tests patch this to fake one."""
    return os.name == "nt"


# Files Windows and macOS put on any Desktop on their own. They don't make a
# Desktop "in use".
_DESKTOP_HOUSEKEEPING = ("desktop.ini", "thumbs.db", ".ds_store", ".localized")


def _desktop_in_use(folder: Path) -> bool:
    """True when the folder holds anything the agent put there (any file or
    folder other than the housekeeping files Windows and macOS add)."""
    try:
        return any(child.name.lower() not in _DESKTOP_HOUSEKEEPING and not child.name.startswith(".")
                   for child in folder.iterdir())
    except OSError:
        return False


def _is_dir(folder: Path) -> bool:
    try:
        return folder.is_dir()
    except OSError:
        return False


def _windows_desktop_without_registry(home: Path, env: Mapping[str, str]) -> Path:
    """The real Desktop on Windows when the registry can't be read (D45).

    Candidates, in order: %USERPROFILE%\\OneDrive\\Desktop, the Desktop in a
    folder OneDrive names in its environment variables, any OneDrive* folder's
    Desktop (like "OneDrive - Agency Name"), then %USERPROFILE%\\Desktop.
    A OneDrive Desktop can be left behind, empty, after OneDrive's Desktop
    backup is turned off, so existing alone isn't enough. The rule:
      1. a Desktop that already holds an Insured OS folder, so an existing
         folder is always found where it is;
      2. else the first Desktop in use (holds anything besides desktop.ini
         and the like), OneDrive ones first, since OneDrive's Desktop backup
         moves everything into its Desktop;
      3. else, all empty: %USERPROFILE%\\Desktop when it exists (an empty
         OneDrive Desktop next to it is most likely the leftover);
      4. else the first OneDrive Desktop that exists;
      5. else %USERPROFILE%\\Desktop, even though it isn't there yet.
    """
    plain = home / "Desktop"
    onedrive: List[Path] = [home / "OneDrive" / "Desktop"]
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = (env.get(var) or "").strip()
        if value:
            onedrive.append(Path(value) / "Desktop")
    try:
        others = sorted(p for p in home.iterdir() if p.name.lower().startswith("onedrive") and p.is_dir())
    except OSError:
        others = []
    onedrive.extend(p / "Desktop" for p in others)
    seen: List[Path] = []
    for candidate in onedrive:
        if candidate not in seen and _is_dir(candidate):
            seen.append(candidate)
    ordered = seen + ([plain] if _is_dir(plain) else [])
    for candidate in ordered:
        if paths.looks_like_data_folder(candidate / DEFAULT_FOLDER_NAME) or \
                paths.settings_damaged(candidate / DEFAULT_FOLDER_NAME):
            return candidate
    for candidate in ordered:
        if _desktop_in_use(candidate):
            return candidate
    if _is_dir(plain):
        return plain
    return seen[0] if seen else plain


def desktop_dir(home=None, platform: Optional[str] = None,
                env: Optional[Mapping[str, str]] = None) -> Path:
    """The agent's real Desktop folder (D45). It may not exist yet.

    Windows: on a real Windows computer the Desktop Windows itself reports
    (the "Desktop" known folder in the registry) always wins, whether or not
    home is passed, so every caller (the finder, ios_init --suggest,
    ios_backup) names the same Desktop. Only an explicit platform or env
    (a test faking another computer) skips the registry. Without the
    registry, see _windows_desktop_without_registry for the rule.
    macOS: ~/Desktop. Linux: XDG_DESKTOP_DIR when set (environment or
    ~/.config/user-dirs.dirs), else ~/Desktop.

    home, platform and env can be passed in so tests can fake any computer.
    """
    faked = platform is not None or env is not None
    system = _system_name(platform)
    env = os.environ if env is None else env
    if home is None:
        profile = (env.get("USERPROFILE") or "").strip() if system == "windows" else ""
        home = Path(profile) if profile else paths._home()
    home = Path(home)

    if system == "windows":
        if not faked and _is_windows_host():
            reg = _windows_registry_desktop()
            if reg is not None:
                return reg
        return _windows_desktop_without_registry(home, env)

    if system == "linux":
        xdg = _xdg_desktop(home, env)
        if xdg is not None:
            return xdg
    return home / "Desktop"


def desktop_data_folder(home=None, platform: Optional[str] = None,
                        env: Optional[Mapping[str, str]] = None) -> Path:
    """Desktop/Insured OS: where a new data folder goes by default."""
    return desktop_dir(home=home, platform=platform, env=env) / DEFAULT_FOLDER_NAME


def folder_choices(fallback: Optional[Dict[str, object]] = None) -> List[Dict[str, str]]:
    """Where a new folder could go outside Claude's desktop app workspace, best first (D45):
    Desktop/Insured OS when the computer has a Desktop, then Google Drive's folder, then the spot
    paths.suggest_data_folder_info() picks (fallback), then the home folder. No path appears twice.
    ios_init.py --suggest and the system check both use this, so they always name the same spot (F4)."""
    if fallback is None:
        fallback = paths.suggest_data_folder_info()
    out: List[Dict[str, str]] = []

    def add(path, label, why):
        if path and all(c["path"] != str(path) for c in out):
            out.append({"path": str(path), "label": label, "why": why})

    desk = desktop_dir()
    try:
        has_desktop = desk.is_dir()
    except OSError:
        has_desktop = False
    if has_desktop:
        add(desk / DEFAULT_FOLDER_NAME, "Desktop",
            "On your Desktop, where it's easy to find. Pick any other place if you'd rather.")
    drive = paths.guess_google_drive_folder()
    if drive is not None:
        add(drive / paths.DEFAULT_FOLDER_NAME, "Google Drive",
            "Inside your Google Drive folder, so it backs up on its own.")
    if fallback.get("path"):
        add(fallback["path"], "Home folder" if drive is None else "Google Drive", fallback["message"])
    add(paths.default_data_folder(), "Home folder", "In your home folder.")
    return out


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _write_csv_header(path: Path, header: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, lineterminator="\n").writerow(header)


def _seed_text(template_name: str, mode: str) -> str:
    src = templates_dir() / template_name
    text = src.read_text(encoding="utf-8")
    text = text.replace("\r\n", "\n")
    if template_name == "agent-profile.md":
        text = re.sub(r'(?m)^mode:\s*""', "mode: " + mode, text, count=1)
    return text


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def ensure_area(data_dir, area):
    """Create an optional area when a tool first needs to write there."""
    name = Path(area).as_posix()
    if name not in LATER_FOLDERS:
        raise ValueError("This isn't an optional Insured OS folder.")
    root = Path(data_dir)
    target = root / name
    target.mkdir(parents=True, exist_ok=True)
    with paths.file_lock(target / ".seed"):
        for rel, template in LATER_SEED_FILES.items():
            path = root / rel
            if path.parent == target and not path.exists():
                _write_text(path, _seed_text(template, "solo"))
        for rel in LATER_CSV_FILES:
            path = root / rel
            if path.parent == target and not path.exists():
                _write_csv_header(path, CSV_HEADERS[rel])
    return target


def create(data_dir, mode: str = "solo", write_pointer: bool = False,
           now: Optional[datetime] = None) -> Dict[str, object]:
    """Build the data folder. Never overwrites. Returns a report:

    {"data_dir": str, "created": [paths], "kept": [paths],
     "pointer": str or None, "findable": bool, "marked": bool}

    marked is True when an older settings.json (one without the Insured OS
    marker) got the marker added, so every script recognises the folder.

    Paths in the report are relative to the data folder, with "/" (folders
    end in "/").
    """
    if mode not in settings.MODES:
        raise ValueError("mode must be one of: " + ", ".join(settings.MODES))
    root = Path(data_dir).expanduser()
    had_logs = (root / "logs").is_dir()
    if paths.is_inside_plugin(root):
        raise ValueError(
            "That folder is inside the Insured OS plugin. Your data has to live somewhere else, "
            "because plugin updates replace the plugin folder. Pick a folder on your Desktop, "
            "in your home folder or in your Google Drive folder.")
    if root.exists() and not root.is_dir():
        raise ValueError("There's a file at that spot, not a folder: %s" % root)

    created: List[str] = []
    kept: List[str] = []

    if root.is_dir():
        kept.append("./")
    else:
        root.mkdir(parents=True)
        created.append("./")

    for folder in FOLDERS:
        p = root / folder
        if p.is_dir():
            kept.append(folder + "/")
        else:
            p.mkdir(parents=True, exist_ok=True)
            created.append(folder + "/")

    for rel, template in SEED_FILES.items():
        p = root / rel
        if p.exists():
            kept.append(rel)
        else:
            _write_text(p, _seed_text(template, mode))
            created.append(rel)

    # The context files: only when the plugin has the template, never over a
    # file that's there. An older agent/goals.md is left exactly as it is.
    for rel, template in CONTEXT_SEED_FILES.items():
        p = root / rel
        if p.exists():
            kept.append(rel)
        elif (templates_dir() / template).is_file():
            _write_text(p, _seed_text(template, mode))
            created.append(rel)
    if (root / LEGACY_GOALS_FILE).exists():
        kept.append(LEGACY_GOALS_FILE)

    for rel in CSV_FILES:
        p = root / rel
        if p.exists():
            kept.append(rel)
        else:
            _write_csv_header(p, CSV_HEADERS[rel])
            created.append(rel)

    for rel in EMPTY_FILES:
        p = root / rel
        if p.exists():
            kept.append(rel)
        else:
            _write_text(p, "")
            created.append(rel)

    sp = settings.settings_path(root)
    marked = False
    if sp.exists():
        kept.append("settings.json")
        marked = _add_marker(root, had_logs)
    else:
        settings.save(root, settings.default_settings(mode=mode, now=now))
        created.append("settings.json")
        if not had_logs:
            rel = "rules/my-rules.json"
            if (root / rel).exists():
                kept.append(rel)
            else:
                _write_text(root / rel, '{"version": 1, "default_level": "warn", "levels": {}}\n')
                created.append(rel)

    pointer = None
    if write_pointer:
        pointer = str(paths.write_pointer(root))

    found = paths.find_data_folder()
    findable = found is not None and _same_path(found, root)
    return {
        "data_dir": str(root.resolve()),
        "created": created,
        "kept": kept,
        "pointer": pointer,
        "findable": findable,
        "marked": marked,
    }


# Keys only an Insured OS settings.json has. An older file with one of these
# (or one in a folder that already had logs/) is ours even without the marker.
_OUR_SETTINGS_KEYS = ("crm", "setup_progress", "setup_later", "license_key", "addons", "texting", "plugin_version")


def _add_marker(root: Path, had_logs: bool) -> bool:
    """Add the insured_os marker and data_version to an older Insured OS
    settings.json that lacks them, keeping everything else. Without the
    marker the other scripts (and Cowork's folder search) don't recognise the
    folder. Only for a settings.json that is clearly ours. True when added."""
    try:
        with settings.locked(root):
            data = settings.load(root, fill_defaults=False)
            if settings.MARKER_KEY in data and "data_version" in data:
                return False
            if not (had_logs or any(k in data for k in _OUR_SETTINGS_KEYS)):
                return False
            data = dict(data)
            data.setdefault(settings.MARKER_KEY, settings.MARKER_VALUE)
            data.setdefault("data_version", settings.DATA_VERSION)
            settings.save(root, data)
            return True
    except (settings.SettingsError, OSError, TimeoutError):
        return False


def _same_path(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def _csv_header(path: Path) -> List[str]:
    """The header of a CSV, skipping blank lines and a byte-order mark the way
    records.read_csv does."""
    header, _delimiter, _nl, has_content = records._head_of_file(path)
    return header if has_content and header else []


def safety_problems(data_dir) -> List[Dict[str, str]]:
    """Safety files that exist but can't be read the way the safety checks
    read them, each as {"file", "message", "fix"} in plain words.

    Reads the opt-out list, consent log and touch log with the same reader
    the checks use (records.read_csv), so "the system check says fine" and
    "every send is blocked" can never both be true. settings.json and
    approvals.jsonl are checked too. Missing files aren't listed here; see
    check() for those.
    """
    root = Path(data_dir).expanduser()
    out: List[Dict[str, str]] = []
    for rel in records.SAFETY_LOGS:
        p = root / rel
        if not p.exists() and not records.pending_path(p).exists():
            continue
        try:
            records.read_csv(p)
        except records.UnreadableFileError as exc:
            out.append({"file": rel, "message": exc.reason, "fix": exc.fix})
        except Exception as exc:  # noqa: BLE001  anything else still means "can't trust it"
            out.append({"file": rel, "message": "%s can't be read (%s)." % (rel, exc.__class__.__name__),
                        "fix": "Close it in any program that has it open and try again."})
    # Every household file on its own, so the check lists each one that can't be read
    # (a ~~~person fence, a block that's never closed, a locked file), not just the first.
    bad_households = 0
    clients = root / "clients"
    for hh in (sorted(clients.glob("*/household.md")) if clients.is_dir() else []):
        try:
            records.read_household_text(hh)
        except records.UnreadableFileError as exc:
            bad_households += 1
            out.append({"file": "clients/%s/household.md" % hh.parent.name, "message": exc.reason, "fix": exc.fix})
        except Exception as exc:  # noqa: BLE001
            bad_households += 1
            out.append({"file": "clients/%s/household.md" % hh.parent.name,
                        "message": "clients/%s/household.md can't be read (%s)." % (hh.parent.name,
                                                                                    exc.__class__.__name__),
                        "fix": "Close it in any program that has it open and try again."})
    try:
        from . import identity
        if bad_households:
            # The households are listed above; read the lead list and the CRM files the same way the checks do.
            for path in records.lead_files(root) + [root / rel for rel in identity.CRM_PEOPLE_FILES]:
                records.read_csv(path)
            for note in sorted((root / identity.RECRUITS_DIR).glob("*.md")) if (root / identity.RECRUITS_DIR).is_dir() else []:
                if note.name.lower() != "readme.md" and not note.name.startswith("."):
                    identity._read_recruit_note(note)  # recruit notes too (added 2026-11-22)
        else:
            identity.load_records(root)  # household files, the lead list, the CRM files and recruit notes, read as the checks do
    except records.UnreadableFileError as exc:
        out.append({"file": "/".join(Path(exc.path).parts[-3:]) if len(Path(exc.path).parts) >= 3 else str(exc.path),
                    "message": exc.reason, "fix": exc.fix})
    except Exception as exc:  # noqa: BLE001  anything else still means "can't trust it"
        out.append({"file": "clients/ or leads/", "message": "Your client or lead files can't be read (%s)."
                    % exc.__class__.__name__, "fix": "Close them in any program that has them open and try again."})
    sp = settings.settings_path(root)
    if sp.is_file():
        try:
            settings.load(root, fill_defaults=False)
        except settings.SettingsError as exc:
            out.append({"file": "settings.json", "message": str(exc),
                        "fix": "Ask Claude to fix settings.json. Your clients and logs aren't affected."})
    approvals = root / "logs" / "approvals.jsonl"
    if approvals.is_file():
        try:
            with open(approvals, "rb") as fh:
                fh.read(1)
        except OSError:
            out.append({"file": "logs/approvals.jsonl",
                        "message": "logs/approvals.jsonl is locked by another program.",
                        "fix": "Close it in any program that has it open and try again."})
    return out


def check(data_dir) -> Dict[str, object]:
    """Report what's missing or broken. Changes nothing.

    {"data_dir", "exists", "ok", "missing": [paths], "problems": [plain sentences],
     "critical": [paths or sentences that block the safety checks], "fixes": [plain sentences],
     "findable": bool}
    ok is True only when nothing is missing and there are no problems.
    fixes holds what to do for problems that running setup again can't
    fix (a damaged or locked log, say).
    """
    root = Path(data_dir).expanduser()
    report: Dict[str, object] = {
        "data_dir": str(root),
        "exists": root.is_dir(),
        "ok": False,
        "missing": [],
        "problems": [],
        "critical": [],
        "fixes": [],
        "findable": False,
    }
    missing: List[str] = report["missing"]  # type: ignore[assignment]
    problems: List[str] = report["problems"]  # type: ignore[assignment]
    critical: List[str] = report["critical"]  # type: ignore[assignment]

    if not root.is_dir():
        problems.append("The Insured OS folder doesn't exist yet. Run setup to create it.")
        critical.append("./")
        return report

    if paths.is_inside_plugin(root):
        problems.append("This folder is inside the plugin folder. Plugin updates would wipe it. Move it out.")
        critical.append("./")

    for folder in FOLDERS:
        if not (root / folder).is_dir():
            missing.append(folder + "/")

    for rel in list(SEED_FILES) + list(CSV_FILES) + list(EMPTY_FILES) + ["settings.json"]:
        if not (root / rel).is_file():
            missing.append(rel)
            if rel in CRITICAL:
                critical.append(rel)

    fixes: List[str] = report["fixes"]  # type: ignore[assignment]
    unsafe = {item["file"]: item for item in safety_problems(root)}
    for rel, item in unsafe.items():
        problems.append(item["message"])
        fixes.append(item["fix"])
        if rel not in critical:
            critical.append(rel)

    for rel in (*CSV_FILES, *LATER_CSV_FILES):
        p = root / rel
        if not p.is_file() or rel in unsafe:
            continue
        try:
            header = _csv_header(p)
        except (OSError, UnicodeDecodeError, csv.Error, records.UnreadableFileError):
            problems.append("%s can't be read." % rel)
            if rel in CRITICAL:
                critical.append(rel)
            continue
        lacking = [c for c in CSV_HEADERS[rel] if c not in header]
        if lacking:
            problems.append("%s is missing these columns: %s." % (rel, ", ".join(lacking)))
            if rel in CRITICAL:
                critical.append(rel)

    sp = settings.settings_path(root)
    if sp.is_file() and "settings.json" not in unsafe:
        try:
            data = settings.load(root, fill_defaults=False)
            for key in ("data_version", "crm", "setup_progress"):
                if key not in data:
                    problems.append("settings.json has no %s entry." % key)
        except settings.SettingsError as exc:
            problems.append(str(exc))
            critical.append("settings.json")

    approvals = root / "logs" / "approvals.jsonl"
    if approvals.is_file():
        try:
            with open(approvals, "r", encoding="utf-8") as fh:
                for n, line in enumerate(fh, 1):
                    if line.strip():
                        json.loads(line)
        except (OSError, UnicodeDecodeError, ValueError):
            problems.append("logs/approvals.jsonl has a line that can't be read.")

    found = paths.find_data_folder()
    report["findable"] = found is not None and _same_path(found, root)
    if not report["findable"]:
        source = paths.resolve_data_folder()[1]
        if source == paths.SOURCE_POINTER_BROKEN:
            problems.append(paths.POINTER_BROKEN)
            fixes.append("Run ios_init.py --path with this folder and --write-pointer to point at it again.")
        elif source == paths.SOURCE_SETTINGS_DAMAGED:
            problems.append(paths.SETTINGS_DAMAGED)
            fixes.append("Run ios_init.py --path with this folder and --repair-settings, after the agent says yes.")
        elif source in paths.MANY_SOURCES:
            problems.append(
                "More than one Insured OS folder is connected in Cowork, so the safety checks "
                "won't guess which one to use. Connect only the one you use.")
        else:
            problems.append(
                "Insured OS can't find this folder on its own yet. Save the pointer "
                "(setup does this) so the safety checks know where to look. In Cowork, "
                "connect this folder or the folder it sits in.")

    report["ok"] = not missing and not problems
    return report


def crm_tabs(addons: Optional[List[str]] = None, money: bool = False) -> List[str]:
    """Tabs for the built-in CRM: the core tabs, add-on tabs that are on, then Dashboard."""
    addons = [a.strip().lower() for a in (addons or [])]
    tabs = list(CORE_CRM_TABS)
    for tab, ids in ADDON_CRM_TABS.items():
        if any(i in addons for i in ids) or (tab == "Money" and money):
            tabs.append(tab)
    tabs.append("Dashboard")
    return tabs


def crm_columns() -> Dict[str, List[str]]:
    """Columns per tab from templates/crm-columns.csv."""
    out: Dict[str, List[str]] = {}
    with open(templates_dir() / "crm-columns.csv", "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            out[row["tab"].strip()] = [c.strip() for c in row["columns"].split(",") if c.strip()]
    return out


def _tab_file_name(tab: str) -> str:
    return tab.lower().replace(" ", "-") + ".csv"


def create_local_crm(data_dir, addons: Optional[List[str]] = None, money: bool = False) -> Dict[str, object]:
    """The fallback CRM: one CSV per tab in <data folder>/crm/. Never overwrites.

    Used only when the agent has neither the Claude Docs connector nor
    Google Sheets, or asks for it. Dashboard is skipped: Claude builds the
    dashboard view on request from the other files.
    """
    root = Path(data_dir).expanduser()
    columns = crm_columns()
    created: List[str] = []
    kept: List[str] = []
    for tab in crm_tabs(addons, money):
        if tab == "Dashboard":
            continue
        rel = LOCAL_CRM_FOLDER + "/" + _tab_file_name(tab)
        p = root / rel
        if p.exists():
            kept.append(rel)
        else:
            _write_csv_header(p, columns[tab])
            created.append(rel)
    return {"data_dir": str(root.resolve()), "created": created, "kept": kept}
