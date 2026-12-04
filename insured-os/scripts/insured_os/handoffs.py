"""Local producer review of an assistant's prepared work, with a limited share copy (C06)."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import followups, paths

WORK = {
    "check-source": "Check the source before completing the item.",
    "confirm-owner": "Confirm who is responsible for the next step.",
    "verify-crm-copy": "Verify whether the record was copied before retrying.",
    "review-preparation": "Review the prepared work and confirm what is still needed.",
}
GAPS = ("missing-information", "permission", "source-conflict", "none")
DECISIONS = ("accepted", "revised", "rejected")
IDENTIFIER = re.compile(r"H-[a-f0-9]{24}")
ACTOR = re.compile(r"[^\W\d_]+(?:[ .’'-][^\W\d_]+)*", re.UNICODE)


def _actor(value):
    text = " ".join(str(value or "").split())
    if not text or len(text) > 60 or not ACTOR.fullmatch(text):
        raise ValueError("Use just the person's staff name for each role.")
    return text


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file(data_dir, key):
    if not isinstance(key, str) or not IDENTIFIER.fullmatch(key):
        raise ValueError("Use a saved handoff reference.")
    return Path(data_dir) / "handoffs" / (key + ".json")


def _save(path, row):
    paths.write_text_safely(path, json.dumps(row, ensure_ascii=False, indent=2) + "\n")


def _share(row):
    fields = ("handoff_id", "buyer", "preparer", "reviewer", "owner", "work", "gap", "state", "revision")
    return {**{field: row[field] for field in fields}, "next_step": WORK[row["work"]],
            "scope": "Preparation and review only. The producer owns the next action."}


def prepare(data_dir, task_id, *, buyer, preparer, reviewer, owner, work, gap, replaces=None, confirmed=False):
    if work not in WORK or gap not in GAPS:
        raise ValueError("Choose the permitted action and the outstanding gap.")
    if task_id not in followups.current_tasks(data_dir):
        raise ValueError("Use a task already in the local task list.")
    buyer, preparer, reviewer, owner = (_actor(person) for person in (buyer, preparer, reviewer, owner))
    revision = 1
    if replaces:
        prior = json.loads(_file(data_dir, replaces).read_text(encoding="utf-8"))
        if (prior["state"] != "revised" or prior["task_id"] != task_id
                or prior["reviewer"].casefold() != reviewer.casefold()):
            raise ValueError("Use the producer’s revision request for this task.")
        revision = prior["revision"] + 1
    proposal = {"task_id": task_id, "buyer": buyer, "preparer": preparer, "reviewer": reviewer, "owner": owner,
                "work": work, "gap": gap, "revision": revision, "replaces": replaces}
    fingerprint = hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()[:24]
    row = {**proposal, "handoff_id": "H-" + fingerprint, "state": "waiting_review", "created_at": _stamp(),
           "decisions": []}
    if confirmed:
        path = _file(data_dir, row["handoff_id"])
        path.parent.mkdir(exist_ok=True)
        with paths.file_lock(path):
            if path.exists():
                row = json.loads(path.read_text(encoding="utf-8"))
            else:
                _save(path, row)
    return _share(row)


def review(data_dir, key, reviewer, decision, revision, confirmed=False):
    if not confirmed or decision not in DECISIONS:
        raise ValueError("The producer must confirm accept, revise or reject.")
    path = _file(data_dir, key)
    if not path.is_file():
        raise ValueError("That handoff wasn't found.")
    with paths.file_lock(path):
        row = json.loads(path.read_text(encoding="utf-8"))
        if row["reviewer"].casefold() != _actor(reviewer).casefold():
            raise ValueError("Use the named producer's decision.")
        if row["state"] != "waiting_review" or row["revision"] != revision:
            raise ValueError("This handoff has already been reviewed. Open the saved copy before proceeding.")
        row["state"] = decision
        row["decisions"].append({"at": _stamp(), "state": decision, "reviewer": row["reviewer"]})
        _save(path, row)
    return _share(row)


def export(data_dir, key, producer, confirmed=False):
    if not confirmed:
        raise ValueError("Get the producer's okay before preparing a share copy.")
    row = json.loads(_file(data_dir, key).read_text(encoding="utf-8"))
    if row["reviewer"].casefold() != _actor(producer).casefold():
        raise ValueError("Only the named producer may approve a share copy.")
    return _share(row)
