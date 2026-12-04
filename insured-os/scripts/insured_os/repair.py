"""Inspect and repair a narrow set of file problems in an agent's folder."""

import codecs
import re
import shutil
from datetime import date
from pathlib import Path

from . import identity, paths, records


_COPY = re.compile(r"^(.+?)[ ._(-]+conflicted[ -]copy\b.*$", re.I)
_HEADER = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*\s*:")


def _inspect(path):
    raw = path.read_bytes()
    changes = []
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16")
        changes.append("convert UTF-16 to UTF-8")
    else:
        text = raw.decode("utf-8-sig")
        if raw.startswith(codecs.BOM_UTF8):
            changes.append("remove a byte-order mark")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        changes.append("use standard line endings")
    lines = text.splitlines(keepends=True)
    if lines and lines[0].strip() == "---" and not any(line.strip() == "---" for line in lines[1:]):
        body = next((i for i, line in enumerate(lines[1:], 1) if line.startswith("# ")), None)
        if body is None or not any(_HEADER.match(line) for line in lines[1:body]) or any(
                line.strip() and not (line.startswith((" ", "\t", "#")) or _HEADER.match(line))
                for line in lines[1:body]):
            return 1, "the opening settings block has no closing line", None
        text = "".join(lines[:body] + ["---\n\n"] + lines[body:])
        return body + 1, "close the settings block before the heading", text
    return 1, ", ".join(changes), text if changes else None


def _copy_original(path):
    suffix = ".before-repair-" + date.today().isoformat()
    target = path.with_name(path.name + suffix)
    counter = 2
    while target.exists():
        target = path.with_name(path.name + suffix + f"-{counter}")
        counter += 1
    shutil.copy2(path, target)
    return target


def _can_quarantine(root, path):
    rel = path.relative_to(root)
    if rel.parts[0] not in ("clients", "recruits"):
        return False
    if not (root / "logs" / "opt-outs.csv").is_file():
        return False
    # A person's current record and aliases can themselves carry stop coverage.
    # Prove that each reachable address keeps that coverage using only the logs.
    for person in identity.people(root):
        if not any(Path(source["file"]) == rel for source in person.records):
            continue
        if person.dnc_status == "internal":
            return False
        contacts = [identity.resolve(root, phone=phone) for phone in person.phones]
        contacts += [identity.resolve(root, email=email) for email in person.emails]
        if any(other.conflict for other in contacts):
            return False
        for channel in (*records.CHANNELS, "linkedin"):
            before = records.opt_out_status(root, channel, person=person)
            if not before["marketing"]:
                continue
            if not contacts:
                return False
            for kind, keys in (("phones", person.phones), ("emails", person.emails)):
                for key in keys:
                    standalone = identity.Person()
                    setattr(standalone, kind, [key])
                    after = records.opt_out_status(root, channel, person=standalone, logs_only=True)
                    if (not after["marketing"] or before["all_messages"] and not after["all_messages"]
                            or not before["preferred_open"] and after["preferred_open"]):
                        return False
    return True


def repair(root, confirmed=False, quarantine=None):
    """Inspect files first. Apply only fixed-format repairs with confirmation."""
    root = Path(root).resolve()
    if paths.is_inside_plugin(root) or not paths.looks_like_data_folder(root):
        raise ValueError("I couldn't find your Insured OS records folder.")
    report = []
    targets = [*(root / "clients").rglob("*.md"), *(root / "recruits").glob("*.md"),
               *(root / "cases").glob("*.md"), *(root / "agent").glob("*.md"),
               *(root / "logs").glob("*.csv"), root / "settings.json"]
    if quarantine:
        path = (root / quarantine).resolve()
        if not path.is_relative_to(root) or path not in targets:
            raise ValueError("Choose one record from the repair list.")
        if not _can_quarantine(root, path):
            raise ValueError("I can't move that record aside safely. I need to keep stops linked to each person.")
        if not confirmed:
            return [{"file": quarantine, "line": 1, "fix": "move to quarantine after your okay"}]
        target = root / "logs" / "quarantine" / path.relative_to(root)
        if target.exists():
            raise ValueError("There's already a saved copy in quarantine.")
        _copy_original(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        path.rename(target)
        return [{"file": quarantine, "line": 1, "fix": "moved to quarantine", "changed": True}]
    for path in sorted(set(targets)):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            continue
        rel = path.relative_to(root).as_posix()
        duplicate = _COPY.match(path.stem)
        try:
            main = path.with_name(duplicate[1].strip() + path.suffix) if duplicate else None
            if main and main.is_file() and main.read_bytes() == path.read_bytes():
                if confirmed:
                    _copy_original(path)
                    path.unlink()
                report.append({"file": rel, "line": 1, "fix": "remove an identical copy", "changed": confirmed})
                continue
            line, why, replacement = _inspect(path)
        except UnicodeDecodeError as exc:
            line, why, replacement = exc.object[:exc.start].count(b"\n") + 1, "there's text I couldn't read", None
        except OSError:
            line, why, replacement = 1, "I couldn't open this file", None
        if not why:
            continue
        if replacement is None:
            try:
                can_move = _can_quarantine(root, path)
            except (OSError, records.UnreadableFileError):
                can_move = False
            fix = f"I can't fix this one on my own. Open it and look at line {line}, or tell me what it should say."
            if can_move:
                fix += " I can move it to quarantine after you confirm."
            report.append({"file": rel, "line": line, "reason": why, "fix": fix, "changed": False})
        else:
            if confirmed:
                _copy_original(path)
                paths.write_text_safely(path, replacement)
            report.append({"file": rel, "line": line, "fix": why, "changed": confirmed})
    return report
