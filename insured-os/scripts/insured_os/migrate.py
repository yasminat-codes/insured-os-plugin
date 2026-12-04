"""Data folder versions and the add-only upgrade between them (contract C07).

Version 1: the folder setup makes (settings.json data_version 1).
Version 2: adds the follow-up records from the audience contracts:
  - tasks.csv at the top of the folder (C01), add-only, newest line per task wins;
  - logs/operations.jsonl (C02), the add-only journal of local saves, CRM copies and outside actions;
  - the pending draft statuses and optional keys of C03 (drafts/pending/ files keep the one format; old files
    without the new keys still read the same).

The upgrade only adds: it makes the two files (a header line, an empty journal) when they aren't there, writes
one journal line saying it ran, and only then sets data_version to 2. Nothing is moved, renamed, rewritten or
deleted, so an interrupted upgrade is finished by running it again, and the old readers see nothing they don't
know (no one but the follow-up tool reads the new files).

Rules it keeps:
- A folder's version is never guessed: settings.json has to say it. No data_version means "ask setup's system
  check", and nothing is written.
- A folder newer than this plugin knows is never written to; the agent updates Insured OS first.
- Conflicted copies of the new files (two computers editing one folder, a sync service's "conflicted copy")
  stop every write until the agent has looked at them; neither copy is picked silently.
- One writer at a time: the settings lock is held while the version changes.

Standard library only.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import paths, settings

CURRENT = 2
SUPPORTED = (1, 2)
TASKS_FILE = "tasks.csv"
JOURNAL = Path("logs") / "operations.jsonl"
_CONFLICT = re.compile(r"(conflict|\(\d{1,2}\)|\s\d{1,2}$|copy)", re.I)
_last_upgrade: Dict[str, Dict[str, object]] = {}


class MigrationError(ValueError):
    """The folder can't be brought to the current version safely; the message says what to do."""


def _task_header() -> List[str]:
    from .followups import TASK_HEADER
    return list(TASK_HEADER)


def folder_version(data_dir) -> Optional[int]:
    """data_version from settings.json, or None when it isn't there (never guessed)."""
    p = Path(data_dir) / "settings.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    v = data.get("data_version") if isinstance(data, dict) else None
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def conflicted_copies(data_dir) -> List[str]:
    """Copies of the version 2 files a sync service left beside them ("tasks (conflicted copy).csv",
    "tasks 2.csv", "operations (1).jsonl"). Folder-relative paths."""
    root = Path(data_dir)
    out = []
    for folder, stem, ext in ((root, "tasks", ".csv"), (root / "logs", "operations", ".jsonl")):
        if not folder.is_dir():
            continue
        for f in folder.iterdir():
            name = f.name
            if not name.lower().endswith(ext) or name.startswith("."):
                continue
            base = name[:-len(ext)]
            if base == stem or not base.lower().startswith(stem):
                continue
            if _CONFLICT.search(base[len(stem):]):
                out.append(str(f.relative_to(root)).replace("\\", "/"))
    return sorted(out)


def plan(data_dir) -> Dict[str, object]:
    """What the upgrade would do, without doing it."""
    root = Path(data_dir)
    v = folder_version(root)
    steps = []
    if not (root / TASKS_FILE).is_file():
        steps.append("make tasks.csv with its header line")
    if not (root / JOURNAL).is_file():
        steps.append("make logs/operations.jsonl (empty)")
    if v == 1:
        steps.append("set data_version to 2 in settings.json")
    return {"from": v, "to": CURRENT, "steps": steps, "conflicts": conflicted_copies(root),
            "needed": v != CURRENT or bool(steps)}


def ensure_current(data_dir, dry_run: bool = False) -> Dict[str, object]:
    """Bring the folder to version 2 (add-only), or raise MigrationError with what to do. Returns the plan
    with "done": True when anything was written. Every writer calls it before its first write."""
    root = Path(data_dir)
    v = folder_version(root)
    if v is None:
        raise MigrationError("I can't tell which version your Insured OS folder is (its settings don't say), "
                             "so I haven't saved anything. Say \"run the system check\" and setup will fix it; then "
                             "ask me again.")
    if v > CURRENT:
        raise MigrationError("This data folder was set up by a newer Insured OS (version %d). Update Insured OS "
                             "before saving follow-ups here, so nothing is written in an older format." % v)
    if v not in SUPPORTED:
        raise MigrationError("This data folder's version (%d) isn't one I know. Run setup's system check." % v)
    conflicts = conflicted_copies(root)
    if conflicts:
        raise MigrationError("There are two copies of your follow-up records (%s), probably from two computers "
                             "or a sync. Nothing more is saved until you look at them: keep the right one and "
                             "move the other out of the folder, then try again." % ", ".join(conflicts))
    p = plan(root)
    if not p["needed"]:
        return dict(p, done=False)
    if dry_run:
        return dict(p, done=False, dry_run=True)
    with settings.locked(root):
        current_version = folder_version(root)
        if current_version not in SUPPORTED or conflicted_copies(root):
            raise MigrationError("The data folder changed during the version check. Nothing was saved. Try again.")
        p = plan(root)
        if not p["needed"]:
            return dict(p, done=False)
        if not (root / TASKS_FILE).is_file():
            buf = ",".join(_task_header()) + "\n"
            paths.write_text_safely(root / TASKS_FILE, buf)
        journal = root / JOURNAL
        if not journal.is_file():
            journal.parent.mkdir(parents=True, exist_ok=True)
            paths.write_text_safely(journal, "")
        if current_version == 1:
            from . import operations
            line = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "operation_id": "migration-1-2", "source_event_id": "data_version", "action": "migration",
                    "target": "data folder", "phase": "reconciled", "attempt": 0,
                    "reason": "added tasks.csv and logs/operations.jsonl (data version 2)", "receipt": ""}
            if not operations.history(root, "migration-1-2"):
                operations._append_event(root, line)
            current = settings.load(root, fill_defaults=False)
            current["data_version"] = CURRENT
            settings.save(root, current)
    result = dict(p, done=True)
    _last_upgrade[str(root.resolve())] = {"from": p["from"], "to": CURRENT, "steps": p["steps"]}
    return result


def take_upgrade_notice(data_dir) -> Optional[Dict[str, object]]:
    """The upgrade this process just made for this folder, once (so the tool can say it in one line), else None."""
    return _last_upgrade.pop(str(Path(data_dir).resolve()), None)
