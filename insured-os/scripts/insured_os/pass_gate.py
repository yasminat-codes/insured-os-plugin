"""The local pass: checked here, and only when this plugin is the public shell.

The account server signs a short pass (Ed25519) when a skill is opened. The skill hands it to
ios_start.py, which checks it with the public key in pass_key.json and keeps it for the session in
the data folder (skill-state/<skill>/tmp/pass.json, a folder backups already skip). The tools that do
paid workflow work ask for a valid pass before they run (require_pass).

Format (contract C4): <base64url(payload JSON)>.<base64url(64-byte signature over the ASCII of the
first part)>, no padding. Payload: {"v":1,"kid","skill","cid","ver","iat","exp"}.

This is a deterrent, not a lock. Anyone technical can edit the check out of their own copy. The
real protection is that the playbooks are not on the computer.

Shell mode. build_shell.py writes shell_mode.json next to this file. Without that file (the full
private plugin, and every test of it) nothing here refuses anything.

Never gated, by rule: ios_optout.py, ios_check.py, every hook and hook script, export, backup and
restore, and reading or keeping the agent's own records. See GATED and UNGATED below: every script in
scripts/cli is on exactly one list, and a test fails when a new script is on neither.

Go-live key. pass_key.json holds {"kid","public_key"}. The copy in the repository is a clearly
marked TEST key (its kid starts with "test-"). At go-live the owner replaces it with the real public
key (raw 32 bytes, base64url, no padding) and the matching kid, then rebuilds the shell:
    1. Make the key pair on the server side; keep the private half as the PASS_SIGNING_KEY secret.
    2. Put the public half and the key id (PASS_KEY_ID) into pass_key.json.
    3. python3 build-tools/shell/build_shell.py, then check_shell.py --release (it fails while a
       test key is still in the shell).

Standard library only, Python 3.9. The Ed25519 code follows the RFC 8032 section 6 reference.
"""

import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEY_FILE = HERE / "pass_key.json"
SHELL_MARKER = HERE / "shell_mode.json"
PASS_FILE_REL = ("tmp", "pass.json")  # inside skill-state/<skill>/
MAX_PASS_CHARS = 2048
CLOCK_SKEW_SECONDS = 300

# Exit code of a gated tool that has no valid pass.
EXIT_NO_PASS = 3

BUY_URL = "https://insuredos.com/pricing"

# Scripts in scripts/cli that do paid workflow work: they compute the plan, the numbers or the next
# action. They check for a pass when this plugin is the shell.
GATED = {
    "ios_application.py": "builds the e-app plan and case packet: a playbook engine",
    "ios_brief.py": "makes the morning list, the wrap and the income math: a playbook engine",
    "ios_care.py": "client care reminders, reviews and money views: a playbook engine",
    "ios_coach.py": "practice sessions, scoring, pathway and plan: a playbook engine",
    "ios_followup.py": "next actions and follow-up drafts from what happened: a playbook engine",
    "ios_kit.py": "the new-family checklist and its page: a playbook engine",
    "ios_needs.py": "the coverage estimate and the pre-application preflight: a playbook engine",
    "ios_sequences.py": "follow-up sequence dates: a playbook engine",
}

# Everything else in scripts/cli stays open, and why.
UNGATED = {
    "ios_activity.py": "reads the agent's own logs",
    "ios_backup.py": "backup and restore of the agent's own folder (never gated)",
    "ios_carriers.py": "keeps the agent's own carrier catalog (their records)",
    "ios_cases.py": "keeps and reads the agent's own case records",
    "ios_check.py": "the compliance check (a safety rule, never gated)",
    "ios_consent.py": "records consent and Do Not Call: the agent's own records and a safety input",
    "ios_context.py": "builds the agent's own start-here file",
    "ios_doctor.py": "the system check, needed to fix a broken install",
    "ios_handoff.py": "prepares a local handoff from the agent's own records; never sends",
    "ios_households.py": "the household map and a share-safe copy of the agent's own records",
    "ios_humanize.py": "checks that a rewrite kept every locked part: part of the send check",
    "ios_import.py": "brings the agent's own book in; setup needs it before any sign-in",
    "ios_init.py": "creates the agent's own folder",
    "ios_leads.py": "keeps the agent's own lead records and consent proof",
    "ios_meetings.py": "writes after-call notes into the agent's own records",
    "ios_optout.py": "records a stop (safety rule one, never gated)",
    "ios_personal.py": "marks a phone or email personal: the agent's own records",
    "ios_profile.py": "the agent's own profile",
    "ios_readiness.py": "reads host evidence; changes nothing",
    "ios_recruits.py": "the agent's own recruit records",
    "ios_routines.py": "records the agent's own routines",
    "ios_rules.py": "the agent's own check levels (the floor stays on)",
    "ios_settings.py": "the agent's own settings",
    "ios_start.py": "loads a skill's local lessons and takes the pass itself",
    "ios_teampack.py": "an agency owner's rules for their own agents",
    "ios_touch.py": "logs a touch the agent made by hand: their own records",
    "ios_voice.py": "the agent's own voice file",
}

# --------------------------------------------------------------------------- Ed25519 (RFC 8032, 6)

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493


def _sha512(data):
    return hashlib.sha512(data).digest()


def _inv(x):
    return pow(x, _P - 2, _P)


_D = -121665 * _inv(121666) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _recover_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_G_Y = 4 * _inv(5) % _P
_G_X = _recover_x(_G_Y, 0)
_G = (_G_X, _G_Y, 1, _G_X * _G_Y % _P)
_ZERO = (0, 1, 1, 0)


def point_add(a, b):
    """Add two points in extended coordinates (RFC 8032, 5.1.4)."""
    t1 = (a[1] - a[0]) * (b[1] - b[0]) % _P
    t2 = (a[1] + a[0]) * (b[1] + b[0]) % _P
    t3 = 2 * a[3] * b[3] * _D % _P
    t4 = 2 * a[2] * b[2] % _P
    e, f, g, h = t2 - t1, t4 - t3, t4 + t3, t2 + t1
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def point_mul(s, point):
    result = _ZERO
    while s > 0:
        if s & 1:
            result = point_add(result, point)
        point = point_add(point, point)
        s >>= 1
    return result


def point_equal(a, b):
    if (a[0] * b[2] - b[0] * a[2]) % _P != 0:
        return False
    return (a[1] * b[2] - b[1] * a[2]) % _P == 0


def point_compress(point):
    zinv = _inv(point[2])
    x = point[0] * zinv % _P
    y = point[1] * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def point_decompress(data):
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def ed25519_verify(public, message, signature):
    """True only when `signature` is a valid Ed25519 signature of `message` under `public`."""
    if len(public) != 32 or len(signature) != 64:
        return False
    a_point = point_decompress(public)
    if a_point is None:
        return False
    r_bytes = signature[:32]
    r_point = point_decompress(r_bytes)
    if r_point is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:
        return False
    h = int.from_bytes(_sha512(r_bytes + public + message), "little") % _Q
    s_b = point_mul(s, _G)
    h_a = point_mul(h, a_point)
    return point_equal(s_b, point_add(r_point, h_a))


# --------------------------------------------------------------------------- the pass


def b64url_decode(text):
    if not isinstance(text, str) or not text or not all(c.isalnum() or c in "-_" for c in text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_key(path=None):
    """{"kid","public_key"} from pass_key.json, or None when this copy has no usable key."""
    try:
        data = json.loads(Path(path or KEY_FILE).read_text(encoding="utf-8"))
        kid, public = data["kid"], b64url_decode(data["public_key"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(kid, str) or not kid or len(public) != 32:
        return None
    return {"kid": kid, "public_key": public}


def verify_pass(token, skill=None, now=None, key=None):
    """Check a pass. Returns (True, payload, "") or (False, None, one plain sentence).

    skill=None accepts a pass for any skill (what a gated tool needs); a name accepts only that one.
    """
    now = time.time() if now is None else now
    key = key or load_key()
    if key is None:
        return False, None, "This copy of Insured OS has no key to check a pass with."
    shape = "That pass isn't in the right shape."
    if not isinstance(token, str) or not token or len(token) > MAX_PASS_CHARS or token.count(".") != 1:
        return False, None, shape
    first, second = token.split(".")
    try:
        signature = b64url_decode(second)
        payload_bytes = b64url_decode(first)
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (ValueError, UnicodeError):
        return False, None, shape
    if not ed25519_verify(key["public_key"], first.encode("ascii"), signature):
        return False, None, "That pass wasn't signed by Insured OS."
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return False, None, shape
    if payload.get("kid") != key["kid"]:
        return False, None, "That pass was made with a different key than this copy of Insured OS knows."
    for name in ("iat", "exp"):
        value = payload.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            return False, None, shape
    if not isinstance(payload.get("skill"), str) or not isinstance(payload.get("cid"), str) \
            or not isinstance(payload.get("ver"), str):
        return False, None, shape
    if payload["exp"] <= now:
        return False, None, "That pass has run out. Open the skill again to get a new one."
    if payload["iat"] > now + CLOCK_SKEW_SECONDS:
        return False, None, "That pass is dated in the future. Check this computer's clock."
    if skill is not None and payload["skill"] != skill:
        return False, None, "That pass is for a different skill."
    return True, payload, ""


# --------------------------------------------------------------------------- shell mode and storage


def is_shell():
    """True only in the generated public shell (build_shell.py writes the marker)."""
    return SHELL_MARKER.is_file()


def pass_path(root, skill):
    return Path(root) / "skill-state" / skill / PASS_FILE_REL[0] / PASS_FILE_REL[1]


def store_pass(root, skill, token):
    """Keep a checked pass for this session. Returns the path, or None when it couldn't be written."""
    target = pass_path(root, skill)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"pass": token}) + "\n", encoding="utf-8")
        os.chmod(str(target), 0o600)
    except OSError:
        return None
    return target


def find_valid_pass(root, now=None, key=None):
    """The payload of any stored pass that still checks out, or None."""
    base = Path(root) / "skill-state"
    try:
        candidates = sorted(base.glob("*/%s/%s" % PASS_FILE_REL))
    except OSError:
        return None
    for path in candidates:
        try:
            token = json.loads(path.read_text(encoding="utf-8")).get("pass")
        except (OSError, ValueError, AttributeError):
            continue
        ok, payload, _ = verify_pass(token, now=now, key=key)
        if ok:
            return payload
    return None


def _data_folder(argv):
    for i, arg in enumerate(argv):
        value = None
        if arg == "--data-dir" and i + 1 < len(argv):
            value = argv[i + 1]
        elif arg.startswith("--data-dir="):
            value = arg.split("=", 1)[1]
        if value:
            folder = Path(value).expanduser()
            return folder if folder.is_dir() else None
    from . import paths
    return paths.find_data_folder()


REFUSAL = ("This part of Insured OS needs your signed-in account: open the skill through Claude so it can sign you in, "
           "or buy Insured OS at %s; your stop requests, safety checks and your own records keep working." % BUY_URL)


def require_pass(tool):
    """Called from a gated script's __main__ block. Does nothing outside the shell."""
    if not is_shell():
        return
    root = _data_folder(sys.argv[1:])
    if root is not None and find_valid_pass(root) is not None:
        return
    print(REFUSAL, file=sys.stderr)
    raise SystemExit(EXIT_NO_PASS)
