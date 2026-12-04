"""Recognize carrier and e-sign pages from an address supplied by the browser."""

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


# Add a fragment here when a new application or e-sign site shows up. Being
# wrong on the careful side only costs the agent one extra confirmation.
EAPP_HOST_WORDS = (
    "docusign", "adobesign", "echosign", "hellosign", "dropboxsign", "signnow", "pandadoc", "firelight",
    "ipipeline", "igo", "eapp", "e-app", "applicint", "ebix", "surelc", "nipr", "agentportal", "producerportal",
)
EAPP_PATH_WORDS = ("eapp", "e-app", "application", "apply", "enroll", "esign", "e-sign", "signature", "checkout")


def _letters(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _carrier_names(data_dir):
    if data_dir is None:
        return ()
    try:
        lines = (Path(data_dir) / "agent" / "carriers.md").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return ()
    names = []
    for line in lines:
        entry = re.match(r"^\s*(?:\|\s*([^|]+)\||(?:[-*]\s+|#{2,6}\s+)(.+))", line)
        if entry:
            name = _letters(next(value for value in entry.groups() if value is not None))
            if name and name not in ("carriers", "carrierfullname", "carriername"):
                names.append(name)
    return names


def looks_like_eapp(url: str, data_dir=None) -> bool:
    try:
        address = urlsplit(url)
        host = (address.hostname or "").lower()
    except ValueError:
        return False
    if address.scheme.lower() not in ("https", "http") or not host:
        return False
    if any(word in host for word in EAPP_HOST_WORDS):
        return True
    if any(word in unquote(address.path).lower() for word in EAPP_PATH_WORDS):
        return any(name in _letters(host) for name in _carrier_names(data_dir))
    return False
