"""The agent's rule levels and the checks that always apply."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path


LEVELS = ("block", "warn", "off")
DEFAULT_LEVEL = "warn"
SETTINGS_FILE = "rules/my-rules.json"

FLOOR_CODES = frozenset({
    "OPTED_OUT", "DNC_INTERNAL", "AUTO_STOP_ON_FILE", "OPT_OUT_SERVICE_ONLY",
    "AGENT_ONLY_ACTION", "NOT_APPROVED",
})

MECHANICAL_CODES = frozenset({
    "ENGINE_ERROR", "UNKNOWN_RECIPIENT", "IDENTITY_MISMATCH", "RECORDS_DIFFER",
    "LOG_FAILED", "REWRITE_INCOMPLETE", "REWRITE_NOT_FINAL", "NOT_SENDABLE",
    "LIST_RECIPIENTS_BLOCKED", "BAD_INPUT",
})

INFO_CODES = frozenset({
    "SEND_AT_PAST", "RULES_FILE", "CONSENT_LOGGED", "AUTO_SEND_OK", "ASKED_FOR_ONLY",
    "KEEP_RECORD", "LIST_CHECKED_EACH", "NY_REG_187",
})

GROUPS = {
    "promises": {
        "name": "Promises and guarantees",
        "what": "Checks for promises about coverage, approval or how a policy will perform.",
        "codes": ("BANNED_CLAIM", "IUL_INVESTMENT", "UNKNOWN_PRODUCT", "CARRIER_NAME"),
    },
    "income": {
        "name": "Income talk and recruits",
        "what": "Checks earnings claims and what recruits can do or be paid for.",
        "codes": ("INCOME_CLAIM", "UNLICENSED_ACTIVITY", "UNLICENSED_PAY", "RECRUIT_READ_AGAIN"),
    },
    "tax_legal": {
        "name": "Tax and legal advice",
        "what": "Checks for advice about someone's taxes or legal situation.",
        "codes": ("TAX_LEGAL_ADVICE",),
    },
    "private_details": {
        "name": "Private details in a message",
        "what": "Checks for private details like health information or policy numbers.",
        "codes": ("SENSITIVE_DATA", "VOICEMAIL_PRIVATE"),
    },
    "gifts": {
        "name": "Gifts and rebates",
        "what": "Checks gift amounts and whether a gift depends on buying insurance.",
        "codes": ("GIFT_CAP", "GIFT_CONDITIONED", "REBATE"),
    },
    "replacement": {
        "name": "Replacing a policy and comparisons",
        "what": "Checks whether existing coverage needs a comparison or a replacement form.",
        "codes": ("REPLACEMENT_NOTICE", "REPLACEMENT_FORM_CHECK", "EXISTING_COVERAGE_UNKNOWN",
                  "REPLACEMENT_PRESSURE", "SUPERLATIVE"),
    },
    "consent": {
        "name": "Permission to contact",
        "what": "Checks consent, contact forms and the National Do Not Call list.",
        "codes": ("NO_CONSENT", "CONSENT_PROOF", "DNC_NO_EBR", "DNC_UNKNOWN", "DNC_CONSENT", "FORM_CONSENT"),
    },
    "hours": {
        "name": "Calling hours and call limits",
        "what": "Checks local contact hours and how often you've contacted someone.",
        "codes": ("OUTSIDE_HOURS", "CALL_CAP", "UNKNOWN_STATE", "TIMEZONE_APPROX"),
    },
    "licensing": {
        "name": "Licensed states and license lines",
        "what": "Checks where you're licensed and which license details need to be shown.",
        "codes": ("NOT_LICENSED_IN_STATE", "LICENSED_STATES_UNKNOWN", "LICENSE_DISCLOSURE",
                  "CA_WEBSITE_DETAILS", "SECURITIES_LICENSE"),
    },
    "channels": {
        "name": "Channel rules",
        "what": "Checks the rules that apply to the way you're sending or publishing something.",
        "codes": ("LINKEDIN_DRAFT_ONLY", "WHATSAPP_TEMPLATE", "OPT_OUT_LANGUAGE", "CAN_SPAM",
                  "TEMPLATE_UNVERIFIED", "STRICT_DEFAULTS", "PURPOSE_LOOKS_LIKE_SALES", "A2P_NOT_REGISTERED"),
    },
    "ads": {
        "name": "Ads and carrier approval",
        "what": "Checks ad categories, targeting and whether a carrier needs to approve an ad.",
        "codes": ("AD_CATEGORY", "AD_TARGETING", "CARRIER_PREAPPROVAL"),
    },
    "applications": {
        "name": "Application readiness",
        "what": "Checks annuity training, the best-interest worksheet and state rules.",
        "codes": ("BI_WORKSHEET_MISSING", "ANNUITY_TRAINING", "STATE_ANNUITY_RULE"),
    },
}

_GROUP_BY_CODE = {code: group_id for group_id, group in GROUPS.items() for code in group["codes"]}


def group_of(code) -> str | None:
    return _GROUP_BY_CODE.get(code)


def load(data_dir, default_override=None) -> dict:
    """Read the agent's choices without letting a broken setting turn off a check."""
    data = None
    source = ""
    if data_dir is not None:
        try:
            with (Path(data_dir) / SETTINGS_FILE).open(encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            if data.get("version", 1) != 1:
                raise ValueError("unknown settings version")
            source = "I used the choices in your rule settings file."
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            data = {}
            source = "I could not read your rule settings file. I used warnings."

    groups = {}
    if data is None:
        # This environment variable exists only so the test suite can run in strict mode.
        default = os.environ.get("INSURED_OS_DEFAULT_RULE_LEVEL")
        if default in LEVELS:
            source = "I used the test suite's default setting."
        else:
            default = DEFAULT_LEVEL
            source = "I used the default warning setting."
    else:
        problems = []
        default = data.get("default_level", DEFAULT_LEVEL)
        if default not in LEVELS:
            default = DEFAULT_LEVEL
            problems.append("I ignored the invalid default and used warnings.")
        entries = data.get("levels", {})
        if not isinstance(entries, dict):
            default = DEFAULT_LEVEL
            problems.append("I ignored the invalid group settings and used warnings.")
        else:
            for group_id, level in entries.items():
                if group_id not in GROUPS:
                    problems.append(f"I ignored the unknown group {group_id!r}.")
                elif level not in LEVELS:
                    groups[group_id] = DEFAULT_LEVEL
                    problems.append(f"I ignored the invalid level for {group_id} and used warnings.")
                else:
                    groups[group_id] = level
        if problems:
            source = " ".join(problems)
    if default_override in LEVELS:
        default = default_override
    return {"default": default, "groups": groups, "source": source}


def level_for(code, loaded) -> str:
    if code in FLOOR_CODES or code in MECHANICAL_CODES:
        return "floor"
    return loaded["groups"].get(group_of(code), loaded["default"])


def save(data_dir, default=None, groups=None, now=None):
    """Replace the settings file atomically. Omitted fields keep their current values."""
    loaded = load(data_dir)
    default = loaded["default"] if default is None else default
    groups = loaded["groups"] if groups is None else groups
    if default not in LEVELS or any(group not in GROUPS or level not in LEVELS for group, level in groups.items()):
        raise ValueError("Choose a known rule group and a level of block, warn or off.")
    if now is None:
        now = datetime.now(timezone.utc)
    updated = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(now, datetime) else now
    path = Path(data_dir) / SETTINGS_FILE
    from .. import backup
    backup.snapshot_before(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            json.dump({"version": 1, "default_level": default, "levels": groups, "updated": updated}, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def describe(loaded) -> list:
    return [{"id": group_id, "name": group["name"], "what": group["what"],
             "level": loaded["groups"].get(group_id, loaded["default"])}
            for group_id, group in GROUPS.items()]
