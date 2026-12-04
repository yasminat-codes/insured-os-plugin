"""Load the state rules and the agent's compliance profile.

Rules come from the copy bundled with the plugin
(skills/compliance-guard/references/state-rules.json). If the agent's data
folder holds a newer copy at rules/state-rules.json (sent by the license
connector) with a higher "version", it's merged in, and for every rule the
stricter of the two wins (later start, earlier end, lower cap, no Sunday
calls if either says so). Until the license connector signs its rules, a
local file can only make things stricter. A local file that drops a state
the bundled rules cover, or has no "federal" block, is not used at all.

Nothing in here may crash a send check. Every loader falls back to a small
built-in rule set and says so, rather than raising.

This is not legal advice. See the "_note" in state-rules.json.
"""

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# insured-os/scripts/insured_os/compliance/rules.py -> insured-os/
PLUGIN_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_RULES = PLUGIN_ROOT / "skills" / "compliance-guard" / "references" / "state-rules.json"

# Used only when the bundled file is missing or broken. Federal floor plus the
# states named in docs/07-compliance.md. Kept deliberately strict.
_MINIMAL_RULES = {
    "version": "0.0.0-builtin",
    "_note": "Built-in fallback. The bundled state-rules.json could not be read.",
    "federal": {
        "call_window_local": ["08:00", "21:00"],
        "optout_max_business_days": 10,
        "ebr_purchase_months": 18,
        "ebr_inquiry_months": 3,
        "gift_cap_default_usd": 25,
    },
    "time_zones": {},
    "states": {
        "FL": {"call_end": "20:00", "max_sales_calls_24h": 3, "cap_channels": ["call", "sms", "voicemail"], "state_dnc_list": True},
        "OK": {"call_end": "20:00", "max_sales_calls_24h": 3, "cap_channels": ["call", "sms", "voicemail"], "state_dnc_list": True},
        "MD": {"call_end": "20:00", "max_sales_calls_24h": 3, "cap_channels": ["call", "sms", "voicemail"]},
        "WA": {"call_end": "20:00"},
        "CA": {"license_number_on_emails": True, "license_number_on_websites": True},
        "NY": {"annuity_rule": "Regulation 187"},
    },
    "state_dnc_lists": ["CO", "FL", "IN", "LA", "MA", "MO", "OK", "PA", "TN", "TX", "WY"],
    "meta_ads": {
        "special_ad_category": "financial_products",
        "accepted_values": ["financial_products", "financial_products_and_services"],
        "restricted_targeting": ["age", "gender", "zip", "postal_code", "zip_codes", "detailed_demographics", "lookalike"],
        "allowed_age_range": [18, 65],
        "min_radius": {"miles": 15, "verify": True},
    },
}

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "Washington DC", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "VI": "the US Virgin Islands", "GU": "Guam", "AS": "American Samoa", "MP": "the Northern Mariana Islands",
}

_cache: Dict[Tuple, dict] = {}


def version_tuple(version) -> Tuple[int, ...]:
    """"2026.11.15" -> (2026, 11, 15). Anything odd sorts lowest."""
    parts = re.findall(r"\d+", str(version or ""))
    return tuple(int(p) for p in parts) if parts else (-1,)


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("states"), dict) else None
    except (OSError, ValueError):
        return None


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


def load_rules(data_dir=None, bundled_path: Optional[Path] = None) -> dict:
    """The rules to use right now. Adds "_source" saying which file won."""
    bundled_path = Path(bundled_path) if bundled_path else BUNDLED_RULES
    local_path = Path(data_dir) / "rules" / "state-rules.json" if data_dir else None
    key = (str(bundled_path), _mtime(bundled_path), str(local_path), _mtime(local_path) if local_path else None)
    if key in _cache:
        return _cache[key]

    bundled = _read_json(bundled_path)
    chosen, source = (bundled, "bundled") if bundled else (dict(_MINIMAL_RULES), "builtin")
    refused = ""
    if local_path is not None and local_path.is_file():
        local = _read_json(local_path)
        if local and version_tuple(local.get("version")) > version_tuple(chosen.get("version")):
            refused = _local_problem(chosen, local)
            if not refused:
                chosen, source = merge_rules(chosen, local), "data-folder"
    chosen = dict(chosen)
    chosen["_source"] = source
    if refused:
        chosen["_local_refused"] = refused
    _cache.clear()
    _cache[key] = chosen
    return chosen


def _local_problem(base: dict, local: dict) -> str:
    """Why a newer local rules file can't be used, in plain words, or "" when it can."""
    if not isinstance(local.get("federal"), dict) or not local.get("federal"):
        return "it has no federal rules"
    missing = sorted(set((base.get("states") or {}).keys()) - set((local.get("states") or {}).keys()))
    if missing:
        return "it leaves out %s" % ", ".join(missing[:6]) + (" and more" if len(missing) > 6 else "")
    return ""


def _later(a, b):
    """The later of two "HH:MM" times (a start), or whichever one is set."""
    if not a or not b:
        return a or b
    return a if str(a) >= str(b) else b


def _earlier(a, b):
    if not a or not b:
        return a or b
    return a if str(a) <= str(b) else b


def _lower(a, b):
    nums = []
    for v in (a, b):
        try:
            if v is not None and not isinstance(v, bool):
                nums.append(float(v))
        except (TypeError, ValueError):
            pass
    if not nums:
        return a if a is not None else b
    low = min(nums)
    return int(low) if low.is_integer() else low


def _union(a, b):
    out = list(a) if isinstance(a, list) else []
    for v in (b if isinstance(b, list) else []):
        if v not in out:
            out.append(v)
    return out


def _window(a, b):
    """Two [start, end] windows -> the overlap (later start, earlier end)."""
    if not (isinstance(a, list) and len(a) == 2):
        return b
    if not (isinstance(b, list) and len(b) == 2):
        return a
    return [_later(a[0], b[0]), _earlier(a[1], b[1])]


_START_KEYS = {"call_start"}
_END_KEYS = {"call_end"}
_LOW_KEYS = {"max_sales_calls_24h", "gift_cap_usd", "gift_cap_default_usd", "ebr_purchase_months", "ebr_inquiry_months",
             "optout_max_business_days", "training_renewal_months"}
_WINDOW_KEYS = {"sunday_window", "call_window_local"}
_FALSE_WINS = {"sunday_calls"}  # False is the stricter value


def _merge_block(base: dict, local: dict) -> dict:
    """One state's (or the federal) rules, the stricter value of each."""
    out = dict(base)
    for key, lv in (local or {}).items():
        if key not in out:
            out[key] = lv
            continue
        bv = out[key]
        if key in _START_KEYS:
            out[key] = _later(bv, lv)
        elif key in _END_KEYS:
            out[key] = _earlier(bv, lv)
        elif key in _LOW_KEYS:
            out[key] = _lower(bv, lv)
        elif key in _WINDOW_KEYS:
            out[key] = _window(bv, lv)
        elif key in _FALSE_WINS:
            out[key] = False if (bv is False or lv is False) else bv
        elif isinstance(bv, bool) or isinstance(lv, bool):
            out[key] = bool(bv) or bool(lv)
        elif isinstance(bv, list) or isinstance(lv, list):
            out[key] = _union(bv, lv)
        # anything else (notes, sources, patterns): the bundled value stays
    return out


def merge_rules(base: dict, local: dict) -> dict:
    """The bundled rules with a newer local file merged in, the stricter value winning everywhere."""
    out = dict(base)
    out["version"] = local.get("version", base.get("version"))
    out["federal"] = _merge_block(base.get("federal") or {}, local.get("federal") or {})
    states = dict(base.get("states") or {})
    for st, rule in (local.get("states") or {}).items():
        if isinstance(rule, dict):
            states[st] = _merge_block(states.get(st) or {}, rule)
    out["states"] = states
    out["state_dnc_lists"] = _union(base.get("state_dnc_lists"), local.get("state_dnc_lists"))
    zones = dict(base.get("time_zones") or {})
    for st, z in (local.get("time_zones") or {}).items():
        zones[st] = _union(zones.get(st), z) if st in zones else z
    out["time_zones"] = zones
    for key in ("meta_ads", "annuity", "replacement"):
        if isinstance(base.get(key), dict) or isinstance(local.get(key), dict):
            out[key] = _merge_block(base.get(key) or {}, local.get(key) or {})
    return out


def rules_version(data_dir=None) -> str:
    return str(load_rules(data_dir).get("version", "unknown"))


# ---------------------------------------------------------------- lookups


# Common written abbreviations (AP style and the like), without the dots: "Fla.", "N.Y.", "Penn.".
_STATE_ABBR = {
    "ala": "AL", "ariz": "AZ", "ark": "AR", "calif": "CA", "cal": "CA", "colo": "CO", "conn": "CT", "del": "DE",
    "fla": "FL", "ga": "GA", "ill": "IL", "ind": "IN", "kan": "KS", "kans": "KS", "ky": "KY", "la": "LA", "md": "MD",
    "mass": "MA", "mich": "MI", "minn": "MN", "miss": "MS", "mo": "MO", "mont": "MT", "neb": "NE", "nebr": "NE",
    "nev": "NV", "nh": "NH", "nj": "NJ", "nm": "NM", "ny": "NY", "nc": "NC", "nd": "ND", "okla": "OK", "ore": "OR",
    "oreg": "OR", "pa": "PA", "penn": "PA", "penna": "PA", "ri": "RI", "sc": "SC", "sd": "SD", "tenn": "TN",
    "tex": "TX", "vt": "VT", "va": "VA", "wash": "WA", "wva": "WV", "wis": "WI", "wisc": "WI", "wyo": "WY",
    "dc": "DC", "washington dc": "DC", "washington d c": "DC", "district of columbia": "DC",
    "us virgin islands": "VI", "virgin islands": "VI", "northern mariana islands": "MP",
}


def norm_state(state) -> str:
    """A state as its two-letter code: "FL", "fl", "Florida", "Fla.", "N.Y." -> "FL"/"NY". "" when it can't be read."""
    raw = str(state or "").strip()
    s = raw.upper()
    if re.fullmatch(r"[A-Z]{2}", s):
        return s
    if not raw:
        return ""
    key = re.sub(r"\s+", " ", raw.replace(".", " ").replace("'", "")).strip().lower()
    if key in _STATE_ABBR:
        return _STATE_ABBR[key]
    squashed = key.replace(" ", "")
    if len(squashed) == 2 and squashed.upper() in STATE_NAMES:
        return squashed.upper()  # "N.Y." -> "ny"
    if squashed in _STATE_ABBR:
        return _STATE_ABBR[squashed]
    for code, name in STATE_NAMES.items():
        if key == name.lower() or key == name.lower().replace("the ", ""):
            return code
    return ""


def state_rule(rules: dict, state: str) -> dict:
    return (rules.get("states") or {}).get(norm_state(state)) or {}


def federal(rules: dict) -> dict:
    return rules.get("federal") or _MINIMAL_RULES["federal"]


def zones_for(rules: dict, state: str) -> List[str]:
    zones = (rules.get("time_zones") or {}).get(norm_state(state))
    if zones:
        return list(zones)
    return list(_FALLBACK_STATE_ZONES.get(norm_state(state), []))


def gift_cap(rules: dict, state: str) -> float:
    cap = state_rule(rules, state).get("gift_cap_usd")
    if cap is None:
        cap = federal(rules).get("gift_cap_default_usd", 25)
    try:
        return float(cap)
    except (TypeError, ValueError):
        return 25.0


def has_state_dnc(rules: dict, state: str) -> bool:
    st = norm_state(state)
    return bool(state_rule(rules, st).get("state_dnc_list")) or st in (rules.get("state_dnc_lists") or [])


# Used only if the rules file has no time zone table.
_E, _C, _M, _P = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"
_FALLBACK_STATE_ZONES = {
    "AL": [_C], "AK": ["America/Anchorage", "America/Adak"], "AZ": ["America/Phoenix", _M], "AR": [_C], "CA": [_P],
    "CO": [_M], "CT": [_E], "DE": [_E], "DC": [_E], "FL": [_E, _C], "GA": [_E], "HI": ["Pacific/Honolulu"],
    "ID": ["America/Boise", _P], "IL": [_C], "IN": ["America/Indiana/Indianapolis", _C], "IA": [_C], "KS": [_C, _M],
    "KY": ["America/Kentucky/Louisville", _C], "LA": [_C], "ME": [_E], "MD": [_E], "MA": [_E],
    "MI": ["America/Detroit", "America/Menominee"], "MN": [_C], "MS": [_C], "MO": [_C], "MT": [_M], "NE": [_C, _M],
    "NV": [_P, _M], "NH": [_E], "NJ": [_E], "NM": [_M], "NY": [_E], "NC": [_E], "ND": [_C, _M], "OH": [_E],
    "OK": [_C], "OR": [_P, "America/Boise"], "PA": [_E], "RI": [_E], "SC": [_E], "SD": [_C, _M], "TN": [_C, _E],
    "TX": [_C, _M], "UT": [_M], "VT": [_E], "VA": [_E], "WA": [_P], "WV": [_E], "WI": [_C], "WY": [_M],
    "PR": ["America/Puerto_Rico"], "VI": ["America/St_Thomas"], "GU": ["Pacific/Guam"],
    "AS": ["Pacific/Pago_Pago"], "MP": ["Pacific/Saipan"],
}


# ---------------------------------------------------------------- agent files


def _strip_comment(value: str) -> str:
    out, quote = [], ""
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or value[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).strip()


def _scalar(raw: str):
    v = _strip_comment(raw)
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [_scalar(x) for x in inner.split(",")] if inner else []
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", ""):
        return None
    return v


def parse_frontmatter(text: str) -> dict:
    """Flat YAML-subset frontmatter: key: value, inline lists, "- item" lists."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict = {}
    last_key = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_]+):\s*(.*)$", line)
        if m:
            last_key = m.group(1)
            out[last_key] = _scalar(m.group(2))
            continue
        m = re.match(r"^\s+-\s*(.*)$", line)
        if m and last_key:
            if not isinstance(out.get(last_key), list):
                out[last_key] = []
            out[last_key].append(_scalar(m.group(1)))
    return out


def load_profile(data_dir) -> Optional[dict]:
    """rules/compliance-profile.md frontmatter, or None if there is no file."""
    if not data_dir:
        return None
    path = Path(data_dir) / "rules" / "compliance-profile.md"
    try:
        from insured_os import records  # type: ignore
        if path.is_file():
            prof = records.read_compliance_profile(data_dir)
            if isinstance(prof, dict):
                return prof
    except Exception:
        pass
    try:
        return parse_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def _settings(data_dir) -> dict:
    try:
        with open(Path(data_dir) / "settings.json", "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def profile_has_content(profile: Optional[dict]) -> bool:
    """Has anyone filled in the compliance profile? The seed file says "not registered" before anyone answers,
    so it counts only once something real is in it: a state, a texting provider, or a registered number."""
    if not isinstance(profile, dict):
        return False
    if profile.get("a2p_10dlc_registered") is True:
        return True
    provider = profile.get("texting_provider")
    return bool(_states_from(profile.get("states_called_into"))) or (isinstance(provider, str) and bool(provider.strip()))


def profile_unfinished(data_dir, profile: Optional[dict]) -> bool:
    """True when the compliance check should use its safest settings (STRICT_DEFAULTS).

    That's when there's a data folder and rules/compliance-profile.md is
    missing or blank, or setup lists the compliance profile under
    setup_later (skipped for now). With no data folder at all this is False:
    the check then works from the item alone and says so in other notes.
    """
    if not data_dir:
        return False
    later = _settings(data_dir).get("setup_later")
    if isinstance(later, list) and "compliance_profile" in [str(x).strip() for x in later]:
        return True
    return not profile_has_content(profile)


def settings_texting(data_dir) -> dict:
    """The texting block from settings.json (only used to point out when it disagrees with the profile)."""
    t = _settings(data_dir).get("texting") if data_dir else None
    return t if isinstance(t, dict) else {}


def _agent_profile(data_dir) -> dict:
    if not data_dir:
        return {}
    try:
        from insured_os import records  # type: ignore
        prof = records.read_agent_profile(data_dir)
        if isinstance(prof, dict):
            return prof
    except Exception:  # noqa: BLE001
        pass
    try:
        return parse_frontmatter((Path(data_dir) / "agent" / "profile.md").read_text(encoding="utf-8-sig"))
    except OSError:
        return {}


def agent_time_zone(data_dir) -> str:
    """The agent's own time zone from agent/profile.md, or "" when it isn't set."""
    tz = _agent_profile(data_dir).get("time_zone")
    return tz.strip() if isinstance(tz, str) else ""


def agent_home_zone(data_dir, rules: Optional[dict] = None) -> str:
    """The agent's time zone for their own logs: time_zone from agent/profile.md, else the time zone of
    their home state (the first state on their license list), else "" (the caller falls back to UTC)."""
    tz = agent_time_zone(data_dir)
    if tz:
        return tz
    try:
        states = licensed_states(data_dir, include_expired=True) or []
    except Exception:  # noqa: BLE001
        states = []
    if not states:
        return ""
    zones = zones_for(rules or {}, states[0])
    return zones[0] if zones else ""


def agent_mailing_address(data_dir) -> str:
    """The agent's physical mailing address from agent/profile.md, or "" when it isn't there."""
    prof = _agent_profile(data_dir)
    for key in ("mailing_address", "business_address", "office_address", "address", "postal_address"):
        v = prof.get(key)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())
    return ""


def agent_license_numbers(data_dir) -> Dict[str, str]:
    """{state: license_number} from agent/licenses.md and agent/profile.md, best effort."""
    found: Dict[str, str] = {}
    if not data_dir:
        return found
    base = Path(data_dir) / "agent"
    try:
        text = (base / "licenses.md").read_text(encoding="utf-8")
        for line in text.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and norm_state(cells[0]) and cells[1] and not set(cells[1]) <= set("-: "):
                found.setdefault(norm_state(cells[0]), cells[1])
            elif len(cells) >= 2 and cells[0].lower() == "california" and cells[1]:
                found.setdefault("CA", cells[1])
    except OSError:
        pass
    try:
        text = (base / "profile.md").read_text(encoding="utf-8")
        for m in re.finditer(r"state:\s*[\"']?([A-Za-z]{2})[\"']?\s*[,\n]\s*license_number:\s*[\"']?([A-Za-z0-9-]+)", text):
            found.setdefault(m.group(1).upper(), m.group(2))
    except OSError:
        pass
    return found


def approved_templates(data_dir) -> Optional[List[dict]]:
    """Rows of rules/approved-templates.md, or None if the file is missing."""
    if not data_dir:
        return None
    path = Path(data_dir) / "rules" / "approved-templates.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    rows: List[dict] = []
    header: Optional[List[str]] = None
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if header is None:
            header = [re.sub(r"[^a-z_]", "", c.lower().replace(" ", "_")) for c in cells]
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue
        rows.append(dict(zip(header, cells)))
    return rows


# ---------------------------------------------------------------- licensed states

_NAME_TO_CODE = {v.lower(): k for k, v in STATE_NAMES.items()}
_NAME_TO_CODE.update({"washington dc": "DC", "district of columbia": "DC", "us virgin islands": "VI",
                      "virgin islands": "VI", "northern mariana islands": "MP"})
_STATE_PAIR = re.compile(r"\bstate['\"]?\s*[:=]\s*['\"]?([A-Za-z][A-Za-z .]*?)['\"]?\s*(?:[,}\n]|$)", re.I)


def state_code(value) -> str:
    """"FL", "fl", "Florida" -> "FL". Anything else -> ""."""
    s = str(value or "").strip().strip("'\"").strip()
    if norm_state(s) and norm_state(s) in STATE_NAMES:
        return norm_state(s)
    return _NAME_TO_CODE.get(re.sub(r"\s+", " ", s).lower().rstrip("."), "")


def _states_from(value) -> List[str]:
    """Pull state codes out of whatever shape the profile's states field has."""
    out: List[str] = []

    def add(code):
        if code and code not in out:
            out.append(code)

    if value is None or isinstance(value, bool):
        return out
    if isinstance(value, dict):
        add(state_code(value.get("state") or value.get("code") or value.get("name")))
        return out
    if isinstance(value, (list, tuple)):
        for v in value:
            for code in _states_from(v):
                add(code)
        return out
    text = str(value)
    pairs = _STATE_PAIR.findall(text)
    if pairs:
        for p in pairs:
            add(state_code(p))
        return out
    for token in re.split(r"[,\[\]\n;|]|\s-\s|^\s*-\s*", text, flags=re.M):
        token = token.strip().lstrip("-").strip()
        if token:
            add(state_code(token))
    return out


def _profile_states_raw(data_dir):
    """The raw "states" value from agent/profile.md frontmatter, or None."""
    path = Path(data_dir) / "agent" / "profile.md"
    if not path.is_file():
        return None
    try:
        from insured_os import records  # type: ignore
        prof = records.read_agent_profile(data_dir)
        if isinstance(prof, dict) and "states" in prof:
            return prof.get("states")
    except Exception:  # noqa: BLE001
        pass
    # Our own reader: the "states:" line plus every indented or "- " line under it.
    try:
        lines = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").split("\n")
    except OSError:
        return None
    if not lines or lines[0].strip() != "---":
        return None
    grabbed: List[str] = []
    inside = False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if inside:
            if line[:1] in (" ", "\t", "-") or not line.strip():
                grabbed.append(_strip_comment(line))
                continue
            break
        m = re.match(r"^states\s*:(.*)$", line)
        if m:
            inside = True
            grabbed.append(_strip_comment(m.group(1)))
    return "\n".join(grabbed) if inside else None


# The profile key agent-profile writes when the agent takes their last licensed state off the list
# (wave 1 review finding 4). With it, an empty states list means "licensed nowhere", not "not filled in yet".
STATES_CLEARED_KEY = "no_licensed_states_since"


def _expiry_day(value):
    """A license end date (2028-06-30) as a date, or None when it's blank or not a date."""
    from datetime import date as _date

    m = re.match(r"^\s*(\d{4})-(\d{2})-(\d{2})\s*$", str(value or ""))
    if not m:
        return None
    try:
        return _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _state_entries(value) -> List[Tuple[str, str]]:
    """[(code, expires)] from a states value: dicts keep their "expires", bare codes have none."""
    out: List[Tuple[str, str]] = []
    seen = set()
    items = value if isinstance(value, (list, tuple)) else [value]
    for v in items:
        exp = str(v.get("expires") or "").strip() if isinstance(v, dict) else ""
        for code in _states_from(v):
            if code not in seen:
                seen.add(code)
                out.append((code, exp))
    return out


def license_info(data_dir=None, item: Optional[dict] = None, on=None) -> dict:
    """Which states the agent can work in on a given day.

    Returns {"states": the states with a license in force (None when we don't know), "expired":
    [(code, "YYYY-MM-DD")] for licenses whose end date is before `on`, "listed": every state on the
    list, "nowhere": True when the agent is known to hold no license in force anywhere}.

    An "agent_states" list on the item wins. Otherwise agent/profile.md: each state's "expires" is read,
    and a license whose end date is before `on` (a date; default today) doesn't count (finding 3). A
    blank end date still counts (we just don't know when it ends). An empty list is "unknown" (setup
    hasn't filled it in), unless the profile says every state was taken off (STATES_CLEARED_KEY), or every
    listed license has ended: then the agent is licensed nowhere (finding 4).
    """
    from datetime import date as _date, datetime as _dt

    if isinstance(on, _dt):
        on = on.date()
    if not isinstance(on, _date):
        on = _date.today()
    entries: List[Tuple[str, str]] = []
    cleared = False
    if isinstance(item, dict) and item.get("agent_states"):
        entries = _state_entries(item.get("agent_states"))
    if not entries and data_dir:
        prof_states, flat = None, {}
        try:
            from insured_os import profile as profile_mod  # type: ignore

            if (Path(data_dir) / "agent" / "profile.md").is_file():
                prof = profile_mod.read_profile(data_dir)
                prof_states = prof.get("states") or []
                flat = prof
        except Exception:  # noqa: BLE001  fall back to the plain reader below
            prof_states = None
        entries = _state_entries(prof_states) if prof_states is not None else []
        if not entries:
            # Our own reader: shapes the profile reader doesn't take (one-line {state: CA} maps and the like).
            try:
                entries = _state_entries(_states_from(_profile_states_raw(data_dir)))
            except Exception:  # noqa: BLE001
                entries = []
        cleared = bool(str(flat.get(STATES_CLEARED_KEY) or "").strip()) if isinstance(flat, dict) else False
    listed = [c for c, _ in entries]
    expired = [(c, e) for c, e in entries if _expiry_day(e) is not None and _expiry_day(e) < on]
    active = [c for c in listed if c not in {x for x, _ in expired}]
    if listed:
        return {"states": active, "expired": expired, "listed": listed, "nowhere": not active}
    if cleared:
        return {"states": [], "expired": [], "listed": [], "nowhere": True}
    return {"states": None, "expired": [], "listed": [], "nowhere": False}


def licensed_states(data_dir=None, item: Optional[dict] = None, on=None,
                    include_expired: bool = False) -> Optional[List[str]]:
    """The states the agent is licensed in today (or on `on`), as two-letter codes.

    An "agent_states" list on the item wins (handy for tests and for skills
    that already know). Otherwise agent/profile.md frontmatter "states".
    A license whose end date has passed is left out (include_expired keeps it).
    None means we don't know (no profile, or a list setup hasn't filled in yet):
    the check only adds a note. [] means licensed nowhere (every state taken
    off the list, or every license ended): quotes and sales are blocked.
    """
    info = license_info(data_dir, item, on)
    if include_expired:
        return info["listed"] or None
    return info["states"]
