"""Read and write settings.json in the agent's data folder.

settings.json records how this agent is set up: mode, CRM, connected
tools, add-ons, backup, routines and which setup steps are done. Schema
from docs/05-onboarding.md plus data_version, created, plugin_version,
crm.sheet_url, setup_later and the insured_os marker.

The insured_os marker ("insured_os": "data-folder") says "this folder is an
Insured OS data folder". paths.py looks for it (or data_version) when it
has to find the folder on its own, for example in a connected folder in
Claude's desktop app.

Older or imported folders: settings.json may hold "crm" as a plain string
("builtin_sheets") and no setup_progress. load() turns the CRM into the
{type, status} object, and infer_progress() lists the setup steps the
files suggest are already done as "proposed", so setup can ask the agent
to confirm them in one line (D30). It never marks a step itself, and it
never proposes the compliance profile. Texting fields missing from the
file are taken from rules/compliance-profile.md, or left out, never filled
with defaults that could contradict that profile.

There is no license key any more (2026-12-03, D-A): the Insured OS account
is checked each session through the account connector, and it is never a
setup step. An older settings.json that still has license_key (at the top,
in setup_progress or in setup_later) reads without error; load() leaves
the key out, so the next save drops it.

Setup lanes (D25, changed 2026-12-03): setup_lane is "fast" (the agent sees
"Quick setup", about 15 minutes), "full" ("Full setup", about 45),
"one-job" ("Fix one thing first", about 5) or "" (not chosen yet, counted
as full). setup_nudges is "on" (default) or "off" (the agent said stop
reminding me). compliance_mode is "" or "safest-defaults": Quick setup's
safest compliance settings. Choosing them never marks the compliance
profile done; it goes on setup_later so the compliance check keeps its
strictest defaults and Insured OS offers the real profile later.
progress() works out the progress line, the step list and the minutes for
every lane. All three keys are add-only: an older settings.json without
them reads as "", "on" and "".

claude_experience (D31) is "", "new", "some" or "daily": the agent's answer
to "How well do you know Claude?", which sets how much setup explains.
team_pack is {} until an agency owner's team starter pack is imported
(ios_teampack.py writes {"from_agency", "imported", "file"} there). Both
are add-only too.

routines (D-D) is {"offered": bool, "created": [...]}: whether the routines
offer was made after the first win, and the scheduled tasks the agent
ticked (routines.py writes them). Add-only.

Skipped setup steps: the agent can skip any step. A skipped step counts as
done in setup_progress (so setup moves on) and its name goes in
setup_later, so Insured OS can offer to finish it later. Doing the step for
real takes it off setup_later.
"""

import copy
import html
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from . import __version__, paths

SETTINGS_FILE = "settings.json"
DATA_VERSION = 1
MARKER_KEY = "insured_os"
MARKER_VALUE = "data-folder"
MODES = ("solo", "owner", "team")

# Setup steps, in the order setup runs them (docs/05-onboarding.md plus
# the system check that comes first). The account check is not a step: it
# runs quietly every session and is never "done" (D-A).
SETUP_STEPS = (
    "system_check",
    "welcome_mode",
    "interview",
    "brand_voice",
    "connect_tools",
    "crm",
    "import_book",
    "compliance_profile",
    "first_win",
)

# Keys an older settings.json can hold that Insured OS no longer uses. load()
# leaves them out (at the top, in setup_progress and in setup_later).
RETIRED_KEYS = ("license_key",)

CRM_TYPES = ("claude-sheets", "google-sheets", "local-csv", "current", "gohighlevel", "hubspot", "other")
CRM_STATUSES = ("connected", "browser", "none")

# Older settings files saved the CRM as one word. Spellings seen, mapped to CRM_TYPES.
LEGACY_CRM_NAMES = {
    "builtin_sheets": "claude-sheets", "builtin-sheets": "claude-sheets", "builtin": "claude-sheets",
    "built-in": "claude-sheets", "claude_sheets": "claude-sheets", "claude-sheets": "claude-sheets",
    "sheets": "claude-sheets",
    "google_sheets": "google-sheets", "google-sheets": "google-sheets", "googlesheets": "google-sheets",
    "local_csv": "local-csv", "local-csv": "local-csv", "csv": "local-csv", "local": "local-csv",
    "gohighlevel": "gohighlevel", "go_high_level": "gohighlevel", "go-high-level": "gohighlevel",
    "ghl": "gohighlevel", "highlevel": "gohighlevel",
    "hubspot": "hubspot", "hub_spot": "hubspot",
}

# Plain names and minutes for each step. The minutes are one figure per
# step, the same in every lane, so they always add up (2026-12-03):
#   Quick setup's 7 steps    15 minutes (its compliance step is only the
#                               check level, 1 of the 9 minutes)
#   the rest of full setup   30 minutes (connecting tools, the book and the
#                               other 8 minutes of the compliance profile)
#   Full setup's 9 steps     45 minutes
#   Fix one thing first      5 minutes (system check, start, short interview)
STEP_INFO = {
    "system_check": ("the system check", 1),
    "welcome_mode": ("how you'd like to set up", 1),
    "interview": ("the interview", 3),
    "brand_voice": ("your brand voice", 4),
    "connect_tools": ("connecting your tools", 10),
    "crm": ("your CRM", 2),
    "import_book": ("bringing in your book", 12),
    "compliance_profile": ("how I check your messages", 9),
    "first_win": ("your first win", 3),
}
# Quick setup's compliance step is the check level alone (the profile questions wait for later).
QUICK_COMPLIANCE_MINUTES = 1

# ------------------------------------------------------------- setup lanes

LANES = ("fast", "full", "one-job")
LANE_NAMES = {"fast": "Quick setup", "full": "Full setup", "one-job": "Fix one thing first"}
PREFERENCE_SWITCHES = ("voice_edit_logging", "voice_tune_up_offers", "backup_reminders")
# key: (label, skill, description). The labels and descriptions are what the agent sees.
FIRST_JOBS = {
    "follow-ups": ("Follow-ups I keep missing", "follow-up",
                   "Drafts your follow-ups each day, so nobody slips through."),
    "pending-cases": ("Pending cases I lose track of", "case-tracker",
                      "Keeps every pending case and its next step in one place."),
    "old-leads": ("Old leads I paid for and never worked", "lead-engine",
                  "Brings in the leads you already paid for and starts working them."),
    "my-day": ("My day: who to call and when", "daily-brief",
               "A short plan each morning: who to call, and when."),
}
NUDGE_VALUES = ("on", "off")
SAFEST = "safest-defaults"
COMPLIANCE_MODES = ("", SAFEST)
CLAUDE_EXPERIENCE = ("new", "some", "daily")

# Quick setup's steps, in its order. connect_tools and import_book wait for full setup.
FAST_LANE_FLOW = (
    "system_check",
    "welcome_mode",
    "interview",
    "brand_voice",
    "crm",
    "compliance_profile",
    "first_win",
)
# Every Quick setup step counts on its progress line (there's no license key step any more).
FAST_LANE_COUNTED = FAST_LANE_FLOW
# Fix one thing first: these three, then the job itself.
ONE_JOB_FLOW = ("system_check", "welcome_mode", "interview")

# Quick setup minutes per step: the same figures as STEP_INFO, except the compliance step.
FAST_STEP_MINUTES = {step: (QUICK_COMPLIANCE_MINUTES if step == "compliance_profile" else STEP_INFO[step][1])
                     for step in FAST_LANE_FLOW}
QUICK_TOTAL = sum(FAST_STEP_MINUTES.values())
FULL_TOTAL = sum(minutes for _label, minutes in STEP_INFO.values())
ONE_JOB_TOTAL = sum(STEP_INFO[step][1] for step in ONE_JOB_FLOW)

BAR_WIDTH = 10


class SettingsError(Exception):
    """settings.json exists but can't be read. The message is plain words."""


def default_settings(mode: str = "solo", now: Optional[datetime] = None) -> Dict[str, object]:
    if mode not in MODES:
        raise ValueError("mode must be one of: " + ", ".join(MODES))
    created = (now or datetime.now()).replace(microsecond=0).isoformat()
    return {
        MARKER_KEY: MARKER_VALUE,
        "data_version": DATA_VERSION,
        "created": created,
        "plugin_version": __version__,
        "mode": mode,
        "crm": {"type": "claude-sheets", "status": "none", "sheet_url": ""},
        "calendar": "",
        "email": "",
        "client_message_tools": [],
        "texting": {"provider": "phone", "a2p_registered": False},
        "whatsapp": {"enabled": False, "provider": ""},
        "notes": "none",
        "social": {"scheduler": "none", "platforms": []},
        "addons": [],
        "setup_progress": {step: False for step in SETUP_STEPS},
        "setup_later": [],
        "setup_lane": "",
        "setup_nudges": "on",
        "python_install_offer": "on",
        "setup_tour_offered": False,
        "first_job": "",
        "first_job_done": False,
        "first_job_offer_seen": False,
        "one_job_parked": [],
        "compliance_mode": "",
        "claude_experience": "",
        "team_pack": {},
        "backup": default_backup(),
        "routines": default_routines(),
        # D51: "off" when the agent says stop asking about 30/90-day check-ins.
        "checkins_offer": "on",
        **dict.fromkeys(PREFERENCE_SWITCHES, "on"),
    }


# Backup (D46, milestone 1b; frequency added 2026-12-03, D-B). method:
# "sync" (a sync app they already use covers the folder), "plugin" (Insured
# OS makes a dated zip, see backup.py), "none" (they said not now) or ""
# (not chosen yet). provider: onedrive, icloud, google-drive, dropbox, none
# or "". frequency: how often dated copies are made: twice-daily, daily
# (recommended), every-3-days, weekly or "" (not chosen). keep: how many
# dated copies to keep; blank means the default for the frequency
# (KEEP_BY_FREQUENCY). Add-only: an older settings.json without "backup"
# reads as these defaults, and an older keep of 8 stays 8.
BACKUP_METHODS = ("", "sync", "plugin", "none")
BACKUP_PROVIDERS = ("", "onedrive", "icloud", "google-drive", "dropbox", "none")
BACKUP_FREQUENCIES = ("twice-daily", "daily", "every-3-days", "weekly")
KEEP_BY_FREQUENCY = {"twice-daily": 14, "daily": 14, "every-3-days": 10, "weekly": 8}
BACKUP_KEEP = 8  # with no frequency chosen


def default_backup() -> Dict[str, object]:
    return {"method": "", "provider": "", "target": "", "last_run": "", "frequency": "", "keep": ""}


def backup_keep(backup: Dict[str, object]) -> int:
    """How many dated copies to keep: backup.keep when the agent set one, else the frequency's default."""
    if not isinstance(backup, dict):
        return BACKUP_KEEP
    keep = backup.get("keep")
    if isinstance(keep, int) and not isinstance(keep, bool) and keep >= 1:
        return keep
    frequency = str(backup.get("frequency") or "").strip().lower()
    return KEEP_BY_FREQUENCY.get(frequency, BACKUP_KEEP)


def default_routines() -> Dict[str, object]:
    return {"offered": False, "created": []}


def settings_path(data_dir) -> Path:
    return Path(data_dir) / SETTINGS_FILE


def _merge_defaults(defaults: Dict[str, object], found: Dict[str, object]) -> Dict[str, object]:
    out = copy.deepcopy(found)
    for key, value in defaults.items():
        if key not in out:
            out[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(out[key], dict):
            out[key] = _merge_defaults(value, out[key])
    return out


def load(data_dir, fill_defaults: bool = True) -> Dict[str, object]:
    """settings.json as a dict. Missing keys are filled from the defaults
    (in memory only). No file gives the defaults. A broken file raises
    SettingsError."""
    path = settings_path(data_dir)
    if not path.is_file():
        return default_settings()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SettingsError(
            "settings.json in your Insured OS folder can't be read (%s). "
            "Run setup again, or ask me to fix the file." % exc.__class__.__name__)
    if not isinstance(data, dict):
        raise SettingsError("settings.json in your Insured OS folder isn't in the right shape. Run setup again.")
    if not fill_defaults:
        return data
    data = _normalise_legacy(data)
    mode = data.get("mode")
    if mode not in MODES:
        mode = _profile_mode(data_dir) or "solo"
    defaults = default_settings(mode=mode)
    defaults["created"] = data.get("created", defaults["created"])
    # Texting facts belong to the compliance profile. Never fill them from
    # defaults (a2p_registered false would contradict a registered number),
    # and when the profile states them, the profile wins.
    facts = _texting_from_profile(data_dir)
    defaults["texting"] = dict(facts)
    out = _merge_defaults(defaults, data)
    if facts:
        texting = out.get("texting")
        texting = dict(texting) if isinstance(texting, dict) else {}
        texting.update(facts)
        out["texting"] = texting
    return out


def _normalise_legacy(data: Dict[str, object]) -> Dict[str, object]:
    """Older shapes into today's shape. crm as a plain string ("builtin_sheets",
    "gohighlevel") becomes {"type": ..., "status": ...}. Retired keys
    (license_key) are left out, at the top, in setup_progress and in
    setup_later, so they're ignored and the next save drops them."""
    if any(key in data for key in RETIRED_KEYS):
        data = {k: v for k, v in data.items() if k not in RETIRED_KEYS}
    progress_ = data.get("setup_progress")
    if isinstance(progress_, dict) and any(key in progress_ for key in RETIRED_KEYS):
        data = dict(data)
        data["setup_progress"] = {k: v for k, v in progress_.items() if k not in RETIRED_KEYS}
    later = data.get("setup_later")
    if isinstance(later, list) and any(str(x) in RETIRED_KEYS for x in later):
        data = dict(data)
        data["setup_later"] = [x for x in later if str(x) not in RETIRED_KEYS]
    crm = data.get("crm")
    if isinstance(crm, str):
        data = dict(data)
        word = crm.strip()
        key = word.lower().replace(" ", "_")
        if not word or key == "none":
            data["crm"] = {"type": "claude-sheets", "status": "none", "sheet_url": ""}
        else:
            ctype = LEGACY_CRM_NAMES.get(key, "other")
            # An older file only named a CRM once the agent had picked it,
            # so it counts as in use.
            new = {"type": ctype, "status": "connected", "sheet_url": ""}
            if ctype == "other":
                new["name"] = word
            data["crm"] = new
    return data


def _profile_fields(data_dir, rel: str) -> Dict[str, object]:
    try:
        from .records import read_frontmatter
        return read_frontmatter(Path(data_dir) / rel)
    except Exception:  # a broken profile must never stop settings from loading
        return {}


def _profile_mode(data_dir) -> Optional[str]:
    mode = _profile_fields(data_dir, "agent/profile.md").get("mode")
    return mode if mode in MODES else None


def _texting_from_profile(data_dir) -> Dict[str, object]:
    """Texting facts from rules/compliance-profile.md, only those it states."""
    prof = _profile_fields(data_dir, "rules/compliance-profile.md")
    out: Dict[str, object] = {}
    provider = prof.get("texting_provider")
    if isinstance(provider, str) and provider.strip():
        out["provider"] = provider.strip()
    a2p = prof.get("a2p_10dlc_registered")
    if isinstance(a2p, bool) and _profile_has_content(prof):
        out["a2p_registered"] = a2p
    return out


def _profile_has_content(prof: Dict[str, object]) -> bool:
    """The seed compliance profile says a2p false before anyone filled it in.
    Only trust its a2p answer once the agent has filled in something real."""
    if prof.get("a2p_10dlc_registered") is True:
        return True
    states = prof.get("states_called_into")
    provider = prof.get("texting_provider")
    return bool(states) or (isinstance(provider, str) and bool(provider.strip()))


def save(data_dir, settings: Dict[str, object]) -> Path:
    """Write settings.json safely: a temp file with a name no other writer
    uses, then swapped in; where the folder refuses the swap (Cowork can), a
    careful in-place write that is read back to check it. Never needs to
    delete a file. See paths.write_text_safely."""
    path = settings_path(data_dir)
    text = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    return paths.write_text_safely(path, text)


def locked(data_dir):
    """Hold settings.json's lock while you read, change and save it, so two
    tasks saving at once (a scheduled task and a chat, say) never lose each
    other's changes. The same process can take it again inside itself."""
    return paths.file_lock(settings_path(data_dir))


def update(data_dir, changes: Dict[str, object]) -> Dict[str, object]:
    """Merge changes into settings.json (nested dicts merge, other values replace) and save."""
    with locked(data_dir):
        current = load(data_dir)

        def merge(base, new):
            for k, v in new.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    merge(base[k], v)
                else:
                    base[k] = copy.deepcopy(v)

        merge(current, changes)
        save(data_dir, current)
        return current


def _later_list(settings: Dict[str, object]) -> List[str]:
    raw = settings.get("setup_later")
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if str(x).strip()]


def mark_step(data_dir, step: str, done: bool = True, later: bool = False) -> Dict[str, object]:
    """Record one setup step and save.

    done=True, later=False: the step is done. It comes off setup_later.
    later=True: the agent skipped it for now. It counts as done (so setup
      moves on) and goes on setup_later so we can offer it again.
    done=False: the step is not done, and not on setup_later either.
    """
    if step not in SETUP_STEPS:
        raise ValueError("unknown setup step: %s" % step)
    with locked(data_dir):
        current = load(data_dir)
        progress = current.get("setup_progress")
        if not isinstance(progress, dict):
            progress = {}
            current["setup_progress"] = progress
        pending = [s for s in _later_list(current) if s != step]
        if later:
            progress[step] = True
            pending.append(step)
        else:
            progress[step] = bool(done)
            if step == "compliance_profile" and done:
                # The agent went through the real profile: the fast lane's
                # safest settings no longer stand in for it.
                current["compliance_mode"] = ""
        # Keep setup_later in setup order, no repeats.
        current["setup_later"] = [s for s in SETUP_STEPS if s in pending] + \
            [s for s in dict.fromkeys(pending) if s not in SETUP_STEPS]
        save(data_dir, current)
        return current


def later_steps(settings: Dict[str, object]) -> List[str]:
    """Steps the agent skipped and may want to finish, in setup order."""
    pending = _later_list(settings)
    return [s for s in SETUP_STEPS if s in pending]


def setup_complete(settings: Dict[str, object]) -> bool:
    """True when every step is marked true. A skipped step (true and on
    setup_later) still counts, because the agent chose to move on."""
    progress = settings.get("setup_progress") or {}
    return all(bool(progress.get(step)) for step in SETUP_STEPS)


def next_setup_step(settings: Dict[str, object]) -> Optional[str]:
    """The first step that isn't marked true yet, or None. Skipped steps are
    passed over; use later_steps() to offer them again.

    In the fast lane, the fast lane's own steps come first, in its order
    (so after brand_voice comes crm, not connect_tools). Once they're all
    marked, the rest of full setup follows in the usual order."""
    progress = settings.get("setup_progress") or {}
    if setup_lane(settings) == "fast":
        for step in FAST_LANE_FLOW:
            if not progress.get(step):
                return step
    for step in SETUP_STEPS:
        if not progress.get(step):
            return step
    return None


def setup_lane(settings: Dict[str, object]) -> str:
    """"fast", "full" or "" (not chosen yet). Anything else reads as ""."""
    lane = settings.get("setup_lane")
    lane = lane.strip().lower() if isinstance(lane, str) else ""
    return lane if lane in LANES else ""


def nudges_on(settings: Dict[str, object]) -> bool:
    """False only when the agent said stop reminding me (setup_nudges "off")."""
    value = settings.get("setup_nudges")
    if value is False:
        return False
    return not (isinstance(value, str) and value.strip().lower() == "off")


def preference_on(current: Dict[str, object], key: str) -> bool:
    return str(current.get(key, "on")).strip().lower() != "off"


def _truly_done(settings: Dict[str, object], step: str) -> bool:
    progress = settings.get("setup_progress") or {}
    return bool(progress.get(step)) and step not in _later_list(settings)


def using_safest_settings(settings: Dict[str, object]) -> bool:
    """True when the agent chose the fast lane's safest compliance settings
    and hasn't gone through the real compliance profile yet."""
    mode = settings.get("compliance_mode")
    return (isinstance(mode, str) and mode.strip() == SAFEST
            and not _truly_done(settings, "compliance_profile"))


def apply_safest_compliance(settings: Dict[str, object]) -> bool:
    """Make a compliance_mode of safest-defaults hold in settings (in
    memory; the caller saves). The compliance profile is never marked done
    by it: it goes on setup_later (so it reads true in setup_progress, setup
    moves on, the compliance check keeps its strictest defaults, and the
    front door offers the real profile later). Does nothing when the real
    profile is already done. True when it changed something."""
    if not using_safest_settings(settings):
        return False
    progress = settings.get("setup_progress")
    if not isinstance(progress, dict):
        progress = {}
        settings["setup_progress"] = progress
    pending = _later_list(settings)
    changed = False
    if "compliance_profile" not in pending:
        pending.append("compliance_profile")
        settings["setup_later"] = [s for s in SETUP_STEPS if s in pending] + \
            [s for s in dict.fromkeys(pending) if s not in SETUP_STEPS]
        changed = True
    if not progress.get("compliance_profile"):
        progress["compliance_profile"] = True
        changed = True
    return changed


def check_lane_values(settings: Dict[str, object]) -> List[str]:
    """Plain-words problems with setup_lane, setup_nudges, compliance_mode
    or claude_experience (empty when they're fine). Used before saving a
    --set."""
    problems = []
    lane = settings.get("setup_lane", "")
    if not (isinstance(lane, str) and lane.strip().lower() in LANES + ("",)):
        problems.append("The setup lane can be fast, full, one-job or blank.")
    nudges = settings.get("setup_nudges", "on")
    if not (isinstance(nudges, str) and nudges.strip().lower() in NUDGE_VALUES):
        problems.append("setup_nudges can be on or off, not %s." % json.dumps(nudges))
    mode = settings.get("compliance_mode", "")
    if not (isinstance(mode, str) and mode.strip() in COMPLIANCE_MODES):
        problems.append("compliance_mode can be safest-defaults or blank, not %s." % json.dumps(mode))
    experience = settings.get("claude_experience", "")
    if not (isinstance(experience, str) and experience.strip().lower() in CLAUDE_EXPERIENCE + ("",)):
        problems.append("claude_experience can be new, some, daily or blank, not %s." % json.dumps(experience))
    return problems


CHECKIN_OFFER_VALUES = ("on", "off")


def check_backup_values(settings: Dict[str, object]) -> List[str]:
    """Plain-words problems with backup.method, backup.provider, backup.keep
    and checkins_offer (empty when they're fine). Only the keys present are
    checked, so pass just what a --set touched. Used before saving a --set."""
    problems = []
    if "backup" in settings:
        backup = settings.get("backup")
        if not isinstance(backup, dict):
            problems.append("backup has to hold method, provider, target, last_run, frequency and keep, not %s."
                            % json.dumps(backup))
        else:
            if "method" in backup:
                method = backup.get("method")
                if not (isinstance(method, str) and method.strip().lower() in BACKUP_METHODS):
                    problems.append("backup.method can be sync, plugin, none or blank, not %s."
                                    % json.dumps(method))
            if "provider" in backup:
                provider = backup.get("provider")
                if not (isinstance(provider, str) and provider.strip().lower() in BACKUP_PROVIDERS):
                    problems.append("backup.provider can be onedrive, icloud, google-drive, dropbox, none "
                                    "or blank, not %s." % json.dumps(provider))
            if "keep" in backup:
                keep = backup.get("keep")
                if keep != "" and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 1):
                    problems.append("backup.keep has to be a whole number, 1 or more (or blank for the "
                                    "default), not %s." % json.dumps(keep))
            if "frequency" in backup:
                frequency = backup.get("frequency")
                if not (isinstance(frequency, str) and frequency.strip().lower() in BACKUP_FREQUENCIES + ("",)):
                    problems.append("backup.frequency can be twice-daily, daily, every-3-days, weekly or blank, "
                                    "not %s." % json.dumps(frequency))
    if "checkins_offer" in settings:
        offer = settings.get("checkins_offer")
        if not (isinstance(offer, str) and offer.strip().lower() in CHECKIN_OFFER_VALUES):
            problems.append("checkins_offer can be on or off, not %s." % json.dumps(offer))
    return problems


def check_routine_values(settings: Dict[str, object]) -> List[str]:
    """Plain-words problems with routines.offered and routines.created (empty when they're fine). Only the
    keys present are checked. routines.created is normally written by ios_routines.py record."""
    problems = []
    routines = settings.get("routines")
    if not isinstance(routines, dict):
        return ["routines has to hold offered and created, not %s." % json.dumps(routines)]
    if "offered" in routines and not isinstance(routines.get("offered"), bool):
        problems.append("routines.offered can be true or false, not %s." % json.dumps(routines.get("offered")))
    if "created" in routines:
        created = routines.get("created")
        if not isinstance(created, list) or any(not isinstance(r, dict) or not r.get("id") for r in created):
            problems.append("routines.created is a list of routines, each with an id. Use ios_routines.py "
                            "record to add one.")
    extra = [k for k in routines if k not in ("offered", "created")]
    if extra:
        problems.append("routines holds offered and created only, not %s." % ", ".join(sorted(extra)))
    return problems


def lane_flow(lane: str) -> tuple:
    """The steps a lane runs, in its order. No lane yet counts as full setup."""
    if lane == "fast":
        return FAST_LANE_FLOW
    if lane == "one-job":
        return ONE_JOB_FLOW
    return SETUP_STEPS


def step_minutes(step: str, lane: str = "full") -> int:
    """Minutes for one step in a lane. Only Quick setup's compliance step differs (the check level alone)."""
    if lane == "fast" and step == "compliance_profile":
        return QUICK_COMPLIANCE_MINUTES
    return STEP_INFO.get(step, ("", 0))[1]


def _minutes(step: str, fast: bool) -> int:
    return step_minutes(step, "fast" if fast else "full")


def _remaining_minutes(settings: Dict[str, object], step: str) -> int:
    """Minutes still needed for a step that isn't done for real: the compliance profile's questions are 8 of
    its 9 minutes once Quick setup's check level stands in for it."""
    if step == "compliance_profile" and using_safest_settings(settings):
        return STEP_INFO[step][1] - QUICK_COMPLIANCE_MINUTES
    return STEP_INFO.get(step, ("", 0))[1]


def lane_step_label(step: str, lane: str = "") -> str:
    """The step's plain name for the agent. Fix one thing first asks the short interview."""
    if lane == "one-job" and step == "interview":
        return "the short interview"
    return step_label(step)


def progress_bar(done: int, total: int, width: int = BAR_WIDTH) -> str:
    """[######----]: plain ASCII, '#' for done and '-' for left. Only full
    when everything is done. Kept for older callers: the progress line no
    longer shows a bar (D-C)."""
    if total <= 0:
        filled = width
    else:
        filled = max(0, min(width, (done * width) // total))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _round_up_5(minutes: int) -> int:
    return 0 if minutes <= 0 else ((minutes + 4) // 5) * 5


def _about(minutes: int) -> str:
    return "about %d minute%s" % (minutes, "" if minutes == 1 else "s")


def _steps_word(n: int) -> str:
    return "%d step%s" % (n, "" if n == 1 else "s")


def step_status(settings: Dict[str, object], step: str) -> str:
    """done, skipped, safest (using the safest settings) or left."""
    if step == "compliance_profile" and using_safest_settings(settings):
        return "safest"
    progress = settings.get("setup_progress") or {}
    if progress.get(step):
        return "skipped" if step in _later_list(settings) else "done"
    return "left"


STATUS_WORDS = {
    "done": "done",
    "skipped": "skipped for later",
    "safest": "using the safest settings for now",
    "left": "left",
}

# The step list's states (D-C): what the page and the agent see.
STATE_WORDS = {
    "done": "Done",
    "now": "Now",
    "next": "Up next",
    "later": "Saved for later",
    "not_in_lane": "Optional",
}

BEFORE_LANE_LINE = ("Next: choose how you'd like to set up. Quick setup takes about %d minutes, full setup "
                    "about %d.")


ONE_JOB_SET_UP_LINE = "Your first job is set up."
# Fix one thing first's three steps are done but the job itself isn't yet (first_job_done is still false).
ONE_JOB_READY_LINE = "Next is your first job."


def progress(settings: Dict[str, object], data_dir=None) -> Dict[str, object]:
    """The setup progress line and what's behind it (D26, changed 2026-12-03 D-C).

    Keys:
      lane          "fast", "full", "one-job" or "" (not chosen yet; counted as full)
      lane_name     "Quick setup", "Full setup", "Fix one thing first" or ""
      phase         "fast"          Quick setup is under way
                    "fast_done"     Quick setup is finished; the rest of full setup is optional
                    "one_job"       Fix one thing first is under way
                    "one_job_done"  its three steps are done; the line says the first job
                                    is set up only once first_job_done is true
                    "full"          full setup (or no lane yet) is under way
                    "full_done"     every step is handled, some saved for later
                    "complete"      every step is done for real
      done          steps done for real, in setup order
      skipped       steps skipped for later (on setup_later), not counting
                    the compliance profile when the safest settings stand in
      safest        ["compliance_profile"] while the safest settings stand
                    in for it, otherwise []
      left          steps not done and not skipped, in setup order (the
                    compliance profile stays here while the safest
                    settings stand in for it)
      step_number, step_total   "Step 3 of 7": the lane's steps handled
                    (done, skipped or using the safest settings) plus one,
                    and how many steps the lane has
      bar_done, bar_total   the lane's steps done (or using the safest
                    settings), and how many it has
      minutes_left  minutes for the lane's steps not handled yet. Once the
                    lane is done: the minutes for the rest of setup
      optional, optional_minutes   the rest of full setup after Quick setup
                    (every step not done for real) and its minutes
      line          the one sentence to show, for example
                    "Step 3 of 7: your brand voice. About 10 minutes left."
      steps         [{key, label, state, minutes, step, status, status_words,
                    counted}]. state is done, now, next, later (skipped for
                    later, or the safest settings standing in) or
                    not_in_lane. step, status, status_words and counted are
                    kept for older callers.
      page_path     where setup-progress.html is (or would be), "" without a folder
      can_do_now    one plain line on what the agent can already do
      nudges        "on" or "off"
      before_lane   true while no lane is picked and welcome_mode isn't done
      lane_minutes  {"fast", "full"}: minutes left in each lane, rounded up to 5
      next_most_useful  fast_done only: the "finish later" step to offer
                    first (D27: brand_voice, import_book, compliance_profile,
                    then the rest), else ""
      bar           "[######----]" (kept for older callers; never shown)

    The minutes always add up: Quick setup's minutes plus the rest of full
    setup's equal full setup's.
    """
    lane = setup_lane(settings)
    status = {step: step_status(settings, step) for step in SETUP_STEPS}
    done = [s for s in SETUP_STEPS if status[s] == "done"]
    skipped = [s for s in SETUP_STEPS if status[s] == "skipped"]
    safest = [s for s in SETUP_STEPS if status[s] == "safest"]
    left = [s for s in SETUP_STEPS if status[s] in ("left", "safest")]
    not_done = [s for s in SETUP_STEPS if status[s] != "done"]

    flow = lane_flow(lane)
    parked = set(settings.get("one_job_parked") or []) if lane == "one-job" else set()
    handled = [s for s in flow if status[s] != "left"]
    pending = [s for s in flow if status[s] == "left"]
    now_step = pending[0] if pending else None
    before_lane = lane == "" and status["welcome_mode"] != "done"
    lane_minutes = {
        "fast": _round_up_5(sum(step_minutes(s, "fast") for s in FAST_LANE_FLOW if status[s] != "done")),
        "full": _round_up_5(sum(_remaining_minutes(settings, s) for s in not_done)),
    }

    if not not_done:
        phase = "complete"
    elif lane == "fast":
        phase = "fast" if pending else "fast_done"
    elif lane == "one-job":
        phase = "one_job" if pending else "one_job_done"
    else:
        phase = "full" if pending else "full_done"

    optional: List[str] = []
    if phase in ("fast", "fast_done"):
        optional = [s for s in SETUP_STEPS if status[s] != "done" and
                    (s not in FAST_LANE_FLOW or s == "compliance_profile" or phase == "fast_done")]
    optional_minutes = sum(_remaining_minutes(settings, s) for s in optional)

    # "Step 3 of 7": where the step under way sits in the lane (steps done, skipped or on the safest
    # settings before it, plus one), so a step skipped further on never pushes the number past it.
    step_number = flow.index(now_step) + 1 if now_step else len(flow)
    if phase in ("fast", "one_job", "full"):
        minutes_left = sum(step_minutes(s, lane) for s in pending)
    elif phase == "complete":
        minutes_left = 0
    else:
        minutes_left = sum(_remaining_minutes(settings, s) for s in not_done)

    if phase == "complete":
        line = "Setup is done."
    elif before_lane:
        line = BEFORE_LANE_LINE % (lane_minutes["fast"] or QUICK_TOTAL, lane_minutes["full"] or FULL_TOTAL)
    elif phase in ("fast", "one_job", "full"):
        line = "Step %d of %d: %s. %s left." % (step_number, len(flow), lane_step_label(now_step, lane),
                                               _about(minutes_left).capitalize())
    elif phase == "fast_done":
        n = len(optional)
        line = ("Quick setup is done. Full setup has %d more step%s, %s, whenever you like."
                % (n, "" if n == 1 else "s", _about(optional_minutes)))
    elif phase == "one_job_done":
        line = ONE_JOB_SET_UP_LINE if settings.get("first_job_done") else ONE_JOB_READY_LINE
    else:  # full_done: everything handled, some saved for later
        line = ("Full setup is done. %s saved for later, %s, whenever you like."
                % (_steps_word(len(not_done)), _about(minutes_left)))

    steps = []
    for s in SETUP_STEPS:
        if status[s] == "done":
            state = "done"
        elif s in parked or (s not in flow and status[s] == "left"):
            state = "not_in_lane"
        elif status[s] in ("skipped", "safest"):
            state = "later"
        elif s == now_step:
            state = "now"
        else:
            state = "next"
        minutes = _remaining_minutes(settings, s) if state in ("later", "not_in_lane") else step_minutes(s, lane)
        steps.append({
            "key": s,
            "label": lane_step_label(s, lane),
            "state": state,
            "minutes": minutes,
            "step": s,
            "status": status[s],
            "status_words": STATUS_WORDS[status[s]],
            "counted": s in flow,
        })
    bar_done = len([s for s in flow if status[s] in ("done", "safest")])
    page_path = str(Path(data_dir) / PROGRESS_PAGE) if data_dir is not None else ""
    return {
        "lane": lane,
        "lane_name": LANE_NAMES.get(lane, ""),
        "phase": phase,
        "done": done,
        "skipped": skipped,
        "safest": safest,
        "left": left,
        "step_number": step_number,
        "step_total": len(flow),
        "bar_done": bar_done,
        "bar_total": len(flow),
        "minutes_left": minutes_left,
        "optional": optional,
        "optional_minutes": optional_minutes,
        "bar": progress_bar(len(flow) if phase in ("complete", "fast_done", "one_job_done", "full_done")
                            else bar_done, len(flow)),
        "line": line,
        "steps": steps,
        "page_path": page_path,
        "can_do_now": can_do_now(settings),
        "nudges": "on" if nudges_on(settings) else "off",
        "before_lane": before_lane,
        "lane_minutes": lane_minutes,
        "next_most_useful": _most_useful(optional) if phase == "fast_done" else "",
    }


def can_do_now(settings: Dict[str, object]) -> str:
    """One plain line on what the agent can already do, from the steps done so far."""
    progress_ = settings.get("setup_progress") or {}
    if progress_.get("first_win") and "first_win" not in _later_list(settings):
        return ("You can already ask for today's call list, follow-ups and drafts. Every draft is checked "
                "before you see it, and nothing goes out without your okay.")
    if _truly_done(settings, "brand_voice"):
        return "You can already ask for drafts in your own voice. Every one is checked before you see it."
    if _truly_done(settings, "interview"):
        return ("You can already ask for a draft or a plan for your day. Every draft is checked before you "
                "see it.")
    return "A few minutes more and you can ask for your first drafts. Nothing ever goes out without your okay."


# The order a Quick setup agent is offered the "finish later" steps (D27): their voice, then their book,
# then the compliance profile, then the rest in setup order.
FINISH_LATER_ORDER = ("brand_voice", "import_book", "compliance_profile")


def _most_useful(optional: List[str]) -> str:
    for step in FINISH_LATER_ORDER:
        if step in optional:
            return step
    return optional[0] if optional else ""


# --------------------------------------------------------------- resuming


def step_label(step: str) -> str:
    return STEP_INFO.get(step, (step.replace("_", " "), 0))[0]


def resume_summary(settings: Dict[str, object]) -> Dict[str, object]:
    """What setup needs to say where it's picking up.

    {"next_step": str or None, "label": str, "minutes": int,
     "minutes_left": int, "done": [steps], "later": [steps],
     "lane": str, "progress_line": str}
    The minutes come from progress(), the same as the progress line, so the
    welcome-back sentence and the line never disagree. next_step follows the
    lane: the lane's own order while it's under way, then, once Quick setup
    is done, the next most useful "finish later" step (D27: their voice,
    their book, the compliance profile, then the rest). minutes is that
    step's minutes as the progress line counts them. progress_line is
    progress()["line"].
    """
    progress_ = settings.get("setup_progress") or {}
    info = progress(settings)
    lane = info["lane"]
    if info["phase"] == "fast_done":
        nxt = info["next_most_useful"] or None
        minutes = _remaining_minutes(settings, nxt) if nxt else 0
    elif info["phase"] == "complete":
        nxt, minutes = None, 0
    else:
        nxt = next_setup_step(settings)
        minutes = step_minutes(nxt, lane) if nxt else 0
    return {
        "next_step": nxt,
        "label": lane_step_label(nxt, lane) if nxt else "",
        "minutes": minutes,
        "minutes_left": info["minutes_left"],
        "done": [s for s in SETUP_STEPS if progress_.get(s) and s not in later_steps(settings)],
        "later": later_steps(settings),
        "lane": lane,
        "progress_line": info["line"],
    }


def _steps_config() -> Dict[str, object]:
    config = paths.plugin_root() / "skills" / "setup" / "references" / "steps.json"
    return json.loads(config.read_text(encoding="utf-8"))


def after_answer_for(prompts: Dict[str, object], step: str, lane: str) -> List[str]:
    """steps.json after_answer for a step: a list, or {lane: list} where the lane decides (no lane: full)."""
    entry = (prompts.get(step) or {}).get("after_answer")
    if isinstance(entry, dict):
        entry = entry.get(lane or "full", entry.get("full"))
    return [str(x) for x in entry] if isinstance(entry, list) else []


def _join_names(names: List[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


def _ask_for_surface(ask, surface: Optional[str] = None):
    """A step's ask with questions meant for one place only (only_in "desktop-app": the Approvals question)
    kept where they apply and left out elsewhere. The only_in key itself is never passed on."""
    if not isinstance(ask, dict) or not isinstance(ask.get("questions"), list):
        return ask
    desktop = paths.detect_surface(surface) == paths.SURFACE_COWORK
    kept = []
    for question in ask["questions"]:
        where = question.get("only_in") if isinstance(question, dict) else None
        if where == "desktop-app" and not desktop:
            continue
        kept.append({k: v for k, v in question.items() if k != "only_in"} if isinstance(question, dict) else question)
    return dict(ask, questions=kept)


def first_words(surface: Optional[str] = None) -> str:
    """What setup says before the system check, for where it's running (F5)."""
    if paths.detect_surface(surface) == paths.SURFACE_COWORK:
        return "First I'll check Claude's workspace has what Insured OS needs. Takes a minute, and I'll fix what I can."
    return "First I'll check your computer has what Insured OS needs. Takes a minute, and I'll fix what I can."


def setup_next(current: Dict[str, object], new_conversation: bool = False,
               surface: Optional[str] = None) -> Dict[str, object]:
    """The next setup turn, with its question and the commands that follow it.

    new_conversation: setup is picking up in a new conversation, so say_first welcomes the agent back and
    names what's done. Within a conversation it only says what's next (F12).
    """
    prompts = _steps_config()
    summary = resume_summary(current)
    info = progress(current)
    lane = setup_lane(current)
    offer_tour = info["phase"] in ("fast_done", "full_done", "complete") and not current.get("setup_tour_offered")
    step = None if offer_tour else summary["next_step"]
    one_job = lane == "one-job"
    job = FIRST_JOBS.get(current.get("first_job"))
    if one_job:
        offer_tour = False
        step = (None if current.get("first_job_done") else summary["next_step"]) if job else "welcome_mode"
    plain = lane_step_label(step, lane) if step else ""
    if not step:
        first = "Here's what you can do now." if offer_tour else "Your setup is ready."
    elif summary["done"] and new_conversation:
        desktop = paths.detect_surface(surface) == paths.SURFACE_COWORK
        done = [(prompts[name].get("spoken_desktop_app") if desktop else None) or prompts[name]["spoken"]
                for name in summary["done"] if name in prompts]
        if done:
            names = _join_names(done)
            first = "Welcome back. %s%s %s done, so next is %s." % (
                names[:1].upper(), names[1:], "is" if len(done) == 1 else "are", plain)
        else:
            first = "Welcome back. Next is %s." % plain
    elif step == "system_check" and not summary["done"]:
        first = first_words(surface)
    else:
        first = "Next is %s." % plain
    ask = _ask_for_surface((prompts.get(step) or {}).get("ask") if step else None, surface)
    out = {
        "step": step, "plain_name": plain, "progress_line": info["line"], "progress_line_position": "above_question",
        "say_first": first, "ask": ask,
        "after_answer": after_answer_for(prompts, step, lane) if step else [],
        "offer_tour": offer_tour, "can_skip": bool(step),
        "skip_command": f"ios_settings.py --later {step}" if step else None,
    }
    if step == "system_check":
        # The check comes before the lane question, so the lane line ("Next: choose how...") waits for it.
        out["progress_line"] = ""
    if step == "interview":
        out["detected_time_zone"] = paths.detected_time_zone(surface)
    if one_job:
        if job:
            out["job_skill"] = job[1]
            out["job_ready"] = step is None and not current.get("first_job_done")
            out["offer_next_job"] = bool(current.get("first_job_done") and not current.get("first_job_offer_seen"))
            if step == "interview":
                # The short interview: only their name and licensed state (one-job.md).
                out["ask"] = {"header": "Your work", "question": "What's your name and licensed state?",
                              "options": []}
            if out["job_ready"]:
                out["say_first"] = "Let's get started on the job you picked."
        else:
            out["say_first"] = "Let's pick the job that would help you most."
            # welcome_mode is already done here: skipping must never put it back on the later list, and the
            # lane's step line ("Step 3 of 3") belongs to the interview, not to this question.
            out["can_skip"] = False
            out["skip_command"] = None
            out["progress_line"] = ""
            # No recommended job: only the agent knows which one costs them most (one-job.md).
            out["ask"] = {"header": "Which job", "question": "Which job should we set up first?",
                          "options": [{"label": label, "description": why, "value": key}
                                      for key, (label, _skill, why) in FIRST_JOBS.items()]}
            out["after_answer"] = ["ios_settings.py --set first_job=<%s>" % "|".join(FIRST_JOBS)]
    return out


def set_one_job_steps(current: Dict[str, object]) -> None:
    """Park the setup steps a selected job doesn't need. Keep earlier choices."""
    done = current.setdefault("setup_progress", {})
    later = set(current.get("setup_later") or [])
    for name in current.get("one_job_parked") or []:
        if name in later:
            later.remove(name)
            done[name] = False
    parked = []
    job = current.get("first_job")
    if setup_lane(current) == "one-job" and job in FIRST_JOBS:
        needed = {"system_check", "welcome_mode", "interview"}
        if job == "old-leads":
            needed.add("import_book")
        done["welcome_mode"] = True
        later.discard("welcome_mode")
        for name in SETUP_STEPS:
            if name not in needed and not done.get(name):
                parked.append(name)
                later.add(name)
                done[name] = True
    current["one_job_parked"] = parked
    current["setup_later"] = [name for name in SETUP_STEPS if name in later]


# ------------------------------------------------- what the files already show


def _has_text_beyond_seed(path: Path, seed: Path) -> bool:
    """True when the file has lines the seed template doesn't, other than
    headings, empty list items and blank fields."""
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8-sig")
        seed_lines = set(l.strip() for l in seed.read_text(encoding="utf-8").splitlines()) if seed.is_file() else set()
    except OSError:
        return False
    from .records import split_frontmatter
    _fm, body = split_frontmatter(text)
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line in seed_lines or line.startswith("#"):
            continue
        bare = line.lstrip("-*0123456789. ").strip()
        if not bare:
            continue
        return True
    return False


def _any_household(data_dir: Path) -> bool:
    clients = data_dir / "clients"
    try:
        return any(p.is_dir() and any(p.glob("*.md")) for p in clients.iterdir() if not p.name.startswith("."))
    except OSError:
        return False


def _any_lead(data_dir: Path) -> bool:
    leads = data_dir / "leads" / "open-leads.csv"
    try:
        from .records import read_csv
        if leads.is_file() and read_csv(leads):
            return True
    except Exception:
        pass
    try:
        return any((data_dir / "leads").glob("*.md"))
    except OSError:
        return False


def _crm_configured(data_dir: Path, current: Dict[str, object]) -> bool:
    crm = current.get("crm")
    if isinstance(crm, dict):
        if crm.get("status") in ("connected", "browser"):
            return True
        if str(crm.get("sheet_url") or "").strip():
            return True
    try:
        return any((data_dir / "crm").glob("*.csv"))
    except OSError:
        return False


def evidence_of_progress(data_dir, current: Dict[str, object],
                         doctor_ready: Optional[bool] = None) -> Dict[str, str]:
    """Setup steps the files show are done, each with a plain reason.

    system_check   the system check says ready for this folder, and the
                   files show at least one other step (so a folder ios_init
                   just made never has its system check proposed: setup
                   marks it after the check itself says ready, F3)
    welcome_mode   the profile is filled in and names solo, owner or team
    interview      agent/profile.md has a name
    brand_voice    agent/brand-voice.md has something beyond the blank template
    crm            a CRM is connected, has a sheet link, or the local CSV CRM exists
    import_book    at least one household or lead is on file
    connect_tools and first_win are never inferred: nothing on file proves them.
    compliance_profile is never inferred either (D30): it's done only when
    the agent has gone through it, so states in the file don't count.
    """
    root = Path(data_dir)
    found: Dict[str, str] = {}
    if doctor_ready is None:
        doctor_ready = _doctor_ready(root)
    if doctor_ready:
        found["system_check"] = "the system check says this computer is ready"
    profile = _profile_fields(root, "agent/profile.md")
    name = profile.get("name")
    if isinstance(name, str) and name.strip():
        found["interview"] = "your profile has your name"
        if profile.get("mode") in MODES:
            found["welcome_mode"] = "your profile says how you work"
    try:
        from .data_folder import templates_dir
        seed = templates_dir() / "brand-voice.md"
    except Exception:
        seed = Path("brand-voice.md")
    if _has_text_beyond_seed(root / "agent" / "brand-voice.md", seed):
        found["brand_voice"] = "your brand voice file is filled in"
    if _crm_configured(root, current):
        found["crm"] = "a CRM is set up"
    if _any_household(root) or _any_lead(root):
        found["import_book"] = "clients or leads are already on file"
    found.pop("compliance_profile", None)  # never inferred (D30)
    if set(found) == {"system_check"}:
        # Nothing else on file: a new folder. The system check is marked by setup once the check says ready.
        found.pop("system_check")
    return {s: found[s] for s in SETUP_STEPS if s in found}


NEVER_PROPOSED = ("compliance_profile", "connect_tools", "first_win")

INFER_NOTE = ("--infer-progress no longer marks steps itself. The steps the files suggest are "
              "done are under proposed: ask the agent to confirm them in one line, then mark "
              "them with --confirm-inferred. The compliance profile is never proposed.")


def infer_progress(data_dir, doctor_ready: Optional[bool] = None) -> Dict[str, object]:
    """The setup steps the files suggest are done, proposed for the agent to
    confirm (D30). Marks nothing.

    Only proposes a step that isn't marked yet: a step that's done, or one
    the agent skipped, is left alone. compliance_profile is never proposed.
    An older settings.json (no marker, no setup_progress, crm as a string)
    is still brought up to today's shape and saved, adding keys only; no
    step changes.

    Returns {"proposed": [{"step", "label", "reason"}], "marked": {} (kept
    for older callers, always empty now), "settings": dict}.
    """
    if doctor_ready is None:
        # The system check can take a moment, so run it before taking the lock.
        doctor_ready = _doctor_ready(data_dir)
    with locked(data_dir):
        current = load(data_dir)
        progress_ = current.get("setup_progress")
        if not isinstance(progress_, dict):
            progress_ = {}
            current["setup_progress"] = progress_
        for step in SETUP_STEPS:
            progress_.setdefault(step, False)
        evidence = evidence_of_progress(data_dir, current, doctor_ready=doctor_ready)
        proposed = [{"step": step, "label": step_label(step), "reason": reason}
                    for step, reason in evidence.items()
                    if step not in NEVER_PROPOSED and not progress_.get(step)]
        if not settings_path(data_dir).is_file() or _needs_saving(data_dir):
            save(data_dir, current)
        return {"proposed": proposed, "marked": {}, "settings": current}


def unproven_steps(data_dir, steps: List[str], doctor_ready: Optional[bool] = None,
                   current: Optional[Dict[str, object]] = None) -> Dict[str, str]:
    """{step: plain reason} for each step the current files don't propose, so it can't be confirmed (D30).
    Works the inference out again from the files as they are now; the system check runs only when
    system_check is one of the steps."""
    for step in steps:
        if step not in SETUP_STEPS:
            raise ValueError("unknown setup step: %s" % step)
    if doctor_ready is None and "system_check" not in steps:
        doctor_ready = False
    evidence = evidence_of_progress(data_dir, current if current is not None else load(data_dir),
                                    doctor_ready=doctor_ready)
    out: Dict[str, str] = {}
    for step in steps:
        if step in NEVER_PROPOSED:
            out[step] = "%s is never worked out from files" % step
        elif step not in evidence:
            out[step] = "nothing in your files shows %s is done" % step_label(step)
    return out


def confirm_inferred(data_dir, steps: List[str], doctor_ready: Optional[bool] = None) -> Dict[str, object]:
    """Mark steps done after the agent confirmed what --infer-progress
    proposed. A step the files don't propose right now can't be confirmed
    (ValueError), and compliance_profile, connect_tools and first_win never
    can: they're marked with --mark-step once really done."""
    unproven = unproven_steps(data_dir, steps, doctor_ready=doctor_ready)
    if unproven:
        raise ValueError("can't confirm %s: %s. Use --mark-step once it's really done."
                         % (", ".join(unproven), "; ".join(unproven.values())))
    current = load(data_dir)
    with locked(data_dir):
        for step in steps:
            current = mark_step(data_dir, step)
    return current


def _doctor_ready(data_dir) -> bool:
    try:
        from . import doctor
        return bool(doctor.run_checks(data_folder=str(Path(data_dir))).get("ready"))
    except Exception:  # noqa: BLE001
        return False


def _needs_saving(data_dir) -> bool:
    """True when the file on disk is in an older shape (no marker, no
    setup_progress, crm as a string), so saving brings it up to date."""
    try:
        raw = load(data_dir, fill_defaults=False)
    except SettingsError:
        return False
    return (MARKER_KEY not in raw or not isinstance(raw.get("setup_progress"), dict)
            or not isinstance(raw.get("crm"), dict))


# ------------------------------------------------- placeholder answers (D30)
#
# Setup runs these before saving an answer. A flag means one plain question
# to the agent, never a refusal: a real number can look odd. When the agent
# says it's right, setup saves it as given (nothing here, and nothing in
# --set, refuses it). Nothing here saves anything or echoes the value back.

CHECK_KEYS = ("npn", "license_number", "phone", "email", "mailing_address", "zip")

_PLACEHOLDER_WORDS = {"test", "testing", "sample", "example", "none", "na", "n/a", "unknown", "tbd",
                      "pending", "asdf", "qwerty", "abc", "abcd", "xxx", "xxxx", "placeholder", "fake",
                      "dummy", "null", "nil", "000"}
# email.com and company.com are real mail domains people use, so they aren't on this list.
_EXAMPLE_DOMAINS = {"example.com", "example.org", "example.net", "test.com", "test.org", "domain.com",
                    "sample.com", "fake.com", "mailinator.com", "yourdomain.com",
                    "yourcompany.com", "noemail.com", "none.com"}
_EXAMPLE_TLDS = ("test", "example", "invalid", "localhost")
_EXAMPLE_LOCALS = {"test", "testing", "example", "sample", "fake", "asdf", "xxx", "noemail", "none",
                   "yourname", "youremail", "firstname.lastname", "first.last", "name", "email"}
_ADDRESS_STREETS = r"(main|fake|any|anywhere|anystreet|test|sample|example|street)"


def _one_char(text: str) -> bool:
    return len(text) > 1 and len(set(text)) == 1


def _sequential(text: str, min_len: int = 4) -> bool:
    """A run like 123456, 987654, 1234567890 or abcdef (the whole value)."""
    if len(text) < min_len:
        return False
    if text.isdigit():
        up = "01234567890123456789"
        down = "98765432109876543210"
        return text in up or text in down
    low = text.lower()
    if low.isalpha():
        letters = "abcdefghijklmnopqrstuvwxyz"
        return low in letters or low in letters[::-1]
    return False


def _repeating(text: str) -> bool:
    """A short unit repeated: 121212, 123123, abab12ab12... (6 or more long)."""
    if len(text) < 6:
        return False
    for size in (2, 3):
        unit = text[:size]
        if len(text) % size == 0 and unit * (len(text) // size) == text:
            return True
    return False


def _strip_separators(value: str) -> str:
    return "".join(ch for ch in value if ch not in " -._/()\t")


ASK_ONCE = ("Ask once, in plain words, using the reason. If the agent says it's right, save it as they gave "
            "it: this check is advice and never blocks a save.")


def _result(key: str, reason: str = "") -> Dict[str, object]:
    """ok False means "ask once", never "don't save": a real number can look odd."""
    return {"key": key, "ok": not reason, "reason": reason, "ask_once": bool(reason),
            "advice": ASK_ONCE if reason else ""}


def _check_npn(value: str) -> str:
    digits = _strip_separators(value)
    if not digits:
        return "it's blank"
    if not digits.isdigit():
        return "an NPN is numbers only"
    if set(digits) == {"0"}:
        return "it's all zeros, which isn't a real NPN"
    if _one_char(digits):
        return "it's the same digit over and over, which looks made up"
    if len(digits) < 4:
        return "it's shorter than a real NPN (they're 4 to 10 digits)"
    if len(digits) > 10:
        return "it's longer than an NPN (they're 10 digits at most)"
    if _sequential(digits):
        return "it's a run of digits in order, which looks made up"
    if _repeating(digits):
        return "it's a repeating pattern, which looks made up"
    return ""


def _check_license(value: str) -> str:
    text = _strip_separators(value)
    if not text:
        return "it's blank"
    if text.lower() in _PLACEHOLDER_WORDS:
        return "it looks like a placeholder, not a license number"
    if not text.isalnum():
        return "a license number is letters and numbers only"
    if set(text) == {"0"}:
        return "it's all zeros, which isn't a real license number"
    if _one_char(text):
        return "it's the same character over and over, which looks made up"
    if len(text) < 4:
        return "it's shorter than a license number usually is"
    if len(text) > 20:
        return "it's longer than a license number usually is"
    if _sequential(text):
        return "it's a run in order (like 123456), which looks made up"
    if _repeating(text):
        return "it's a repeating pattern, which looks made up"
    return ""


_EXTENSION = re.compile(r"\s*(?:,|;)?\s*(?:ext\.?|extension|x|#)\s*\d{1,6}\s*$", re.I)


def _check_phone(value: str) -> str:
    raw = value.strip()
    if not raw:
        return "it's blank"
    raw = _EXTENSION.sub("", raw)  # (215) 482-9311 ext 4: the extension is fine; check the number
    digits = "".join(ch for ch in raw if ch.isdigit())
    others = [ch for ch in raw if not ch.isdigit() and ch not in " -.()+\t"]
    if others:
        return "a phone number is digits only"
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return "a US phone number has 10 digits (with the area code)"
    area, exchange, line = digits[:3], digits[3:6], digits[6:]
    if area == "555" and exchange == "555":
        return "it looks like a placeholder number, not a real phone"
    if _one_char(digits):
        return "it's the same digit over and over, which looks made up"
    if _sequential(digits, min_len=10):
        return "it's a run of digits in order, which looks made up"
    if exchange == "555" and line.startswith("01"):
        return "looks like a sample number (555-01xx numbers are set aside for examples)"
    if exchange == "555" and line == "1212":
        return "555-1212 is directory assistance, not a personal number"
    if area[0] in "01" or area == "555":
        return "the area code isn't a real US area code"
    if exchange[0] in "01":
        return "the middle three digits can't start with 0 or 1 in a real US number"
    return ""


def _check_email(value: str) -> str:
    text = value.strip().lower()
    if not text:
        return "it's blank"
    if text.count("@") != 1:
        return "an email address has one @"
    local, domain = text.split("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith(".") or " " in text:
        return "it doesn't look like a full email address"
    tld = domain.rsplit(".", 1)[-1]
    if tld in _EXAMPLE_TLDS:
        return "that domain is set aside for examples, so it can't get mail"
    if domain in _EXAMPLE_DOMAINS or domain.endswith(".example.com") or domain.startswith("example."):
        return "it uses an example domain (like example.com), so it looks like a placeholder"
    if local in _EXAMPLE_LOCALS:
        return "it looks like a placeholder address"
    return ""


def _check_address(value: str) -> str:
    text = " ".join(value.strip().split())
    low = text.lower()
    if not text:
        return "it's blank"
    if low.strip(" .") in _PLACEHOLDER_WORDS or low in ("address", "street address", "my address"):
        return "it looks like a placeholder, not an address"
    if re.match(r"^(123|1234|12345)\s+" + _ADDRESS_STREETS + r"\b", low):
        if re.match(r"^123\s+main\b", low):
            return "123 Main St is the classic sample address, so it looks like a placeholder"
        return "it looks like a sample address"
    if re.match(r"^742\s+evergreen\s+terrace\b", low):
        return "that's a TV address, so it looks like a placeholder"
    if re.search(r"\b(fake|test|sample|example|placeholder)\s+(st|street|ave|avenue|rd|road|lane|ln|blvd)\b", low):
        return "it looks like a sample address"
    if len(text) < 6:
        return "it's too short to be a full mailing address"
    if not any(ch.isdigit() for ch in text):
        return "it has no street or box number, so it may not be complete"
    return ""


def _check_zip(value: str) -> str:
    text = value.strip()
    if not text:
        return "it's blank"
    digits = text.replace("-", "").replace(" ", "")
    if not digits.isdigit():
        return "a ZIP code is numbers only"
    if len(digits) not in (5, 9):
        return "a ZIP code has 5 digits (or 9 with the extra four)"
    five = digits[:5]
    if _one_char(five):
        return "it's the same digit over and over, which looks made up"
    if _sequential(five, min_len=5):
        return "it looks like a sample ZIP (a run like 12345)"
    return ""


_CHECKERS = {
    "npn": _check_npn,
    "license_number": _check_license,
    "phone": _check_phone,
    "email": _check_email,
    "mailing_address": _check_address,
    "zip": _check_zip,
}


def check_value(key: str, value: str) -> Dict[str, object]:
    """{"key", "ok", "reason", "ask_once", "advice"} for one answer. ok False
    means ask the agent one plain question before saving it (reason is plain
    words); if they confirm it's right, save it as given. It's advice: it
    never blocks a save. Raises ValueError for a key it doesn't know."""
    key = key.strip().lower()
    if key not in _CHECKERS:
        raise ValueError("can't check %s. It checks: %s" % (key, ", ".join(CHECK_KEYS)))
    return _result(key, _CHECKERS[key](value if isinstance(value, str) else str(value)))


# ---------------------------------------------------- progress page (D26, D-C)

PROGRESS_PAGE = "setup-progress.html"

# The Insured OS look (the website's identity): warm paper, ink, one orange
# accent, square edges, the system sans at regular weights, generous space.
# Self-contained: no scripts, no fonts or files from anywhere else, no icons.
_PAGE_STYLE = """
:root { --paper: #f4f3ef; --sheet: #fbfaf7; --ink: #1d1d1d; --muted: #67645e; --line: #d9d6cf;
        --soft: #ebe9e3; --orange: #ea6227; --orange-ink: #8b310d; }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; background: var(--paper); color: var(--ink);
       font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
       font-weight: 400; font-size: 16px; line-height: 1.5; }
main { max-width: 760px; margin: 0 auto; padding: 56px 32px 72px; }
.eyebrow { display: flex; justify-content: space-between; align-items: baseline; gap: 16px;
           font-size: 13px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--muted);
           border-bottom: 1px solid var(--ink); padding-bottom: 12px; margin: 0 0 40px; }
.eyebrow b { font-weight: 500; color: var(--ink); letter-spacing: 0.12em; }
h1 { font-size: 34px; font-weight: 400; letter-spacing: -0.01em; line-height: 1.15; margin: 0 0 8px; }
.lane { color: var(--muted); margin: 0 0 40px; font-size: 17px; }
.figure { display: flex; align-items: flex-end; gap: 20px; flex-wrap: wrap; margin: 0 0 20px; }
.figure .count { font-size: 104px; line-height: 0.9; font-weight: 400; letter-spacing: -0.04em;
         font-variant-numeric: tabular-nums; margin: 0; }
.figure .count small { font-size: 0.42em; letter-spacing: -0.01em; color: var(--muted); }
.figure .caption { margin: 0 0 8px; font-size: 17px; max-width: 360px; }
.figure .caption strong { font-weight: 500; }
.bar { height: 18px; background: var(--soft); border: 1px solid var(--ink); margin: 0 0 48px;
       -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.bar span { display: block; height: 100%; background: var(--orange); }
h2 { font-size: 13px; font-weight: 500; letter-spacing: 0.08em; text-transform: uppercase; color: var(--muted);
     margin: 0 0 4px; }
ol { list-style: none; margin: 0 0 40px; padding: 0; border-top: 1px solid var(--line); }
li { display: grid; grid-template-columns: 22px 1fr auto; align-items: center; column-gap: 16px;
     padding: 16px 0; border-bottom: 1px solid var(--line); break-inside: avoid; }
.mark { width: 14px; height: 14px; border: 1.5px solid var(--ink); background: transparent;
        -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.name { font-size: 18px; }
.tag { font-size: 13px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted);
       text-align: right; white-space: nowrap; }
.tag em { font-style: normal; display: block; letter-spacing: 0; text-transform: none; font-size: 14px; }
.done .mark { background: var(--ink); }
.done .name { color: var(--muted); }
.now { background: var(--sheet); box-shadow: inset 4px 0 0 var(--orange); padding-left: 14px; padding-right: 14px; }
.now .mark { border-color: var(--orange); background: var(--orange); }
.now .name { font-weight: 500; }
.now .tag { color: var(--orange-ink); }
.later .mark { border-style: dashed; }
.not_in_lane .mark { border-color: var(--line); }
.not_in_lane .name { color: var(--muted); }
.left { font-size: 22px; margin: 0 0 8px; }
.cando { margin: 0 0 40px; max-width: 560px; }
.foot { border-top: 1px solid var(--line); padding-top: 16px; color: var(--muted); font-size: 14px; }
.foot p { margin: 0 0 6px; }
@media (max-width: 560px) {
  main { padding: 32px 16px 48px; }
  h1 { font-size: 28px; }
  .figure .count { font-size: 76px; }
  li { grid-template-columns: 18px 1fr; row-gap: 4px; }
  .tag { grid-column: 2; text-align: left; }
  .tag em { display: inline; margin-left: 8px; }
}
@media print {
  body { background: #ffffff; }
  main { padding: 0; max-width: none; }
  .now { box-shadow: none; border-left: 4px solid var(--orange); padding-left: 8px; }
}
"""


def _page_headline(info: Dict[str, object]) -> str:
    phase = info["phase"]
    if phase == "complete":
        return "Setup is done."
    if phase == "fast_done":
        return "Quick setup is done."
    if phase == "one_job_done":
        return info["line"]
    if phase == "full_done":
        return "Full setup is done."
    if info["before_lane"]:
        return "Let's get you set up."
    return "Your setup is under way."


def _page_lane_words(info: Dict[str, object]) -> str:
    lane = info["lane"]
    if info["before_lane"] or not lane:
        if info["before_lane"]:
            return ("Pick how you'd like to set up: Quick setup takes about %d minutes, full setup about %d. "
                    "You can switch any time." % (QUICK_TOTAL, FULL_TOTAL))
        return "Full setup, about %d minutes in all." % FULL_TOTAL
    total = {"fast": QUICK_TOTAL, "full": FULL_TOTAL, "one-job": ONE_JOB_TOTAL}[lane]
    return "%s, about %d minutes in all. You can stop and pick up any time." % (LANE_NAMES[lane], total)


def _page_now_html(info: Dict[str, object]) -> str:
    """The line under the big figure: the step under way, or what's left after Quick setup. HTML."""
    now = [s for s in info["steps"] if s["state"] == "now"]
    if info["phase"] == "fast_done":
        return html.escape(info["line"].split(". ", 1)[1] if ". " in info["line"] else info["line"])
    if info["phase"] in ("one_job_done", "complete", "full_done") or not now:
        return ""
    return "Now: <strong>%s</strong>" % html.escape(now[0]["label"])


def progress_page_html(settings: Dict[str, object], now: Optional[datetime] = None) -> str:
    """The setup checklist page: a designed, self-contained page in the
    Insured OS look. No scripts, nothing loaded from anywhere else, no
    emojis or icon fonts; it prints cleanly and works at phone width. It
    holds only step names, states and minutes, never the agent's details."""
    info = progress(settings)
    esc = html.escape
    stamp = (now or datetime.now()).replace(microsecond=0).strftime("%B %d, %Y at %H:%M").replace(" 0", " ")
    total = info["step_total"]
    done_count = total if info["phase"] == "complete" else info["bar_done"]
    percent = 0 if total <= 0 else int(round(100.0 * done_count / total))
    lane_rows, other_rows = [], []
    for item in info["steps"]:
        tag = STATE_WORDS[item["state"]]
        minutes = "" if item["state"] == "done" else "<em>%d min</em>" % item["minutes"]
        label = item["label"][:1].upper() + item["label"][1:]
        row = ('<li class="%s"><span class="mark" aria-hidden="true"></span><span class="name">%s</span>'
               '<span class="tag">%s%s</span></li>' % (item["state"], esc(label), esc(tag), minutes))
        (other_rows if item["state"] == "not_in_lane" else lane_rows).append(row)
    lane = info["lane"]
    if lane == "fast":
        other_title = "The rest of full setup, whenever you like"
    elif lane == "one-job":
        other_title = "The rest of setup, whenever you like"
    else:
        other_title = "Whenever you like"
    sections = ['<h2>%s</h2>\n<ol>\n%s\n</ol>' % (esc(LANE_NAMES.get(lane) or "Your steps"), "\n".join(lane_rows))]
    if other_rows:
        sections.append('<h2>%s</h2>\n<ol>\n%s\n</ol>' % (esc(other_title), "\n".join(other_rows)))
    if info["phase"] == "complete":
        left_words = "Nothing left to do."
    elif info["phase"] in ("fast", "one_job", "full"):
        left_words = "About %d minute%s left." % (info["minutes_left"], "" if info["minutes_left"] == 1 else "s")
    elif info["phase"] == "one_job_done":
        left_words = ("The rest of setup can wait, whenever you like." if settings.get("first_job_done")
                      else "Next, your first job. The rest of setup can wait.")
    else:
        left_words = "%s left, whenever you like." % _about(info["minutes_left"]).capitalize()
    if info["phase"] == "complete":
        foot = "Everything's in place. Ask for whatever you need."
    else:
        foot = "To pick up where you left off, say 'finish setup'."
    now_html = _page_now_html(info)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="refresh" content="20">\n'
        "<title>Your Insured OS setup</title>\n"
        "<style>%s</style>\n</head>\n<body>\n<main>\n"
        '<p class="eyebrow"><b>Insured OS</b><span>Setup checklist</span></p>\n'
        "<h1>%s</h1>\n"
        '<p class="lane">%s</p>\n'
        '<div class="figure"><p class="count">%d <small>of %d</small></p><p class="caption">steps done%s</p></div>\n'
        '<div class="bar" role="img" aria-label="%d of %d steps done"><span style="width: %d%%"></span></div>\n'
        "%s\n"
        '<p class="left">%s</p>\n'
        '<p class="cando">%s</p>\n'
        '<div class="foot"><p>%s</p><p>Updated %s. This page updates itself after each step and refreshes on its own while open.</p></div>\n'
        "</main>\n</body>\n</html>\n"
        % (_PAGE_STYLE.strip(), esc(_page_headline(info)), esc(_page_lane_words(info)),
           done_count, total, ("<br>" + now_html) if now_html else "",
           done_count, total, percent, "\n".join(sections), esc(left_words), esc(info["can_do_now"]),
           esc(foot), esc(stamp)))


def write_progress_page(data_dir, settings_: Optional[Dict[str, object]] = None,
                        now: Optional[datetime] = None) -> Path:
    """Write <data folder>/setup-progress.html, replacing the last one. A
    whole-file write (temp file swapped in, or a checked in-place write
    where the folder refuses the swap). Takes no lock: nothing else writes
    this page, and a lock file would be one more thing left in the folder."""
    current = settings_ if settings_ is not None else load(data_dir)
    path = Path(data_dir) / PROGRESS_PAGE
    return paths.write_text_safely(path, progress_page_html(current, now=now))


def refresh_progress_page(data_dir, settings_: Optional[Dict[str, object]] = None) -> Optional[Path]:
    """Rewrite the page only when it's already there (the agent asked for it once). None when there's no
    page. An OSError is left to the caller to say plainly."""
    if not (Path(data_dir) / PROGRESS_PAGE).is_file():
        return None
    return write_progress_page(data_dir, settings_)


# ---------------------------------------------------- interview (F6)

INTERVIEW_KEYS = (("name", "your name"), ("states", "where you're licensed"), ("products", "what you sell"),
                  ("time_zone", "your time zone"))


def interview_missing(data_dir, lane: str = "") -> List[str]:
    """Plain names of the interview facts still blank in agent/profile.md (empty when all are there): the
    four (name, states, products, time zone), or only name and states for Fix one thing first's short
    interview."""
    profile = _profile_fields(data_dir, "agent/profile.md")
    keys = INTERVIEW_KEYS[:2] if lane == "one-job" else INTERVIEW_KEYS
    missing = []
    for key, words in keys:
        value = profile.get(key)
        if isinstance(value, (list, tuple, dict)):
            filled = any(str(v).strip() for v in (value.values() if isinstance(value, dict) else value))
        else:
            filled = bool(str(value or "").strip())
        if not filled:
            missing.append(words)
    return missing
