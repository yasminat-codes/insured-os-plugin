"""The brand voice tool: scrub personal details, read social exports, work out
style numbers and voice strength, check the voice file, and learn from edits.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_voice.py scrub --in sample.txt [--out clean.txt]
    scripts/run scripts/cli/ios_voice.py scrub < sample.txt          (text on standard input, nothing saved)
    scripts/run scripts/cli/ios_voice.py extract --file Shares.csv [--kind linkedin|facebook|instagram|auto]
    scripts/run scripts/cli/ios_voice.py stats --in samples.txt       (or a folder, or standard input)
    scripts/run scripts/cli/ios_voice.py strength --sources gmail,linkedin --words 1800
    scripts/run scripts/cli/ios_voice.py strength --file agent/brand-voice.md --words 1800 [--save]
    scripts/run scripts/cli/ios_voice.py check --file agent/brand-voice.md   (or --file - for standard input)
    scripts/run scripts/cli/ios_voice.py save --words 1800 < voice.md     (checks first, saves only if clean)
    scripts/run scripts/cli/ios_voice.py log-edit --before draft.txt --after sent.txt --channel email
    scripts/run scripts/cli/ios_voice.py tune-up-done
Add --data-dir "<folder>" to point at the data folder; otherwise Insured OS
finds it (save, log-edit and tune-up-done need it; the others use it to know
the agent's own name, goes_by and website, which are kept, and the names on
file, which are scrubbed). Add --no-names-on-file to skip reading the names
on file (for tests). Add --json for JSON out.

scrub: email addresses become [email], phone numbers [phone], policy-like
  codes, Medicare numbers and long numbers [number], SSNs (with dashes,
  spaces, dots or "last four") [ssn], dollar amounts [amount], street
  addresses, PO boxes and city, state and ZIP [address], links [link] (links
  on the agent's own website are kept, see --own-domain), dates [date] (the
  4th of July stays), ages tied to a person [age], names [name] (after a
  greeting, a title, "my client" or "his wife", before 's, at the start of a
  line before a comma, in a sign-off or an introduction, after "with",
  "for", "from", "to" and the like, next to another name, "the Adeyemi
  family", common first names, and people on file in the data folder,
  matched with their capital letter; a name on file that's also an everyday
  word, like Will or Hope, only as a full name or in a greeting or sign-off),
  and health details [health] (conditions in English and Spanish, with or
  without accents, medicines, "medication", height and weight). The agent's
  own name, agency and goes_by stay; the short forms of their first name
  (Michael: Mike) stay where they sign or introduce themselves. It can still
  miss a detail, so read what it gives back. Never sends anything anywhere.
  Add --email for sent email: quoted replies (lines starting with >, and
  everything after "On ... wrote:") go first.
extract: reads a social data export (a file, an unzipped folder or the .zip)
  and prints only the agent's own post text, scrubbed, one sample per item,
  separated by lines holding only ---. LinkedIn: Shares.csv (ShareCommentary)
  and Articles HTML. Facebook: your_posts*.json (data[].post). Instagram:
  posts_*.json (media[].title or title). If the expected field is missing,
  it uses the longest text field and says which one. Other people's comments,
  tags and names are never kept.
stats: style numbers from the agent's own samples (samples separated by ---
  lines, or extract's --json output), scrubbed first, so greetings and
  sign-offs come back as patterns like "Hi [name],": words, sentence length and spread,
  contractions, questions, exclamations, emojis, greetings and sign-offs,
  first person, a rough reading grade, short lines, and rule flags (old
  wording a new draft must never copy, like "guaranteed").
strength: starter, good or strong. starter: only best-practice, samples or
  picker. good: a real source and about 300 words or more. strong: two kinds
  of real source (email, social, spoken, web, texts) and about 1,500 words.
  With --file the sources come from the voice file; --save writes the label.
check: the voice file's frontmatter keys, the four headings, the two lines
  that are always in "Things I never say", no emojis, no personal details
  the scrubber can find in the text (with the names on file; it would change
  nothing, and no example starts by calling someone by name), and approved
  is a date or blank. Each line with a detail is listed with the kind of
  detail and how the line would read with placeholders, never the detail.
save: reads the whole voice file on standard input, works out the strength
  (with --words), runs the check, and only when it's clean writes
  agent/brand-voice.md in one swap. A file that fails is never written, and
  approved must be a date (save only after the agent's yes). With --tune-up,
  name, version, strength, sources, languages, approved, updated and the
  edit count are kept exactly as the saved file has them, and the body lines
  that changed are listed (lines_changed). Every save lists the example
  messages with no [name] (examples_without_name); --examples-say-name makes
  any such example a problem, for a voice that uses first names.
log-edit: the agent changed a draft before approving it. Saves a short
  word-level summary (what was cut and added, at most 12 words a phrase,
  scrubbed, and phrases that still look personal dropped), never the drafts,
  to <data folder>/skill-state/brand-voice/edits.jsonl, raises
  edits_since_tune_up in the voice file by one, and says whether a tune-up
  is due (3 or more edits since the last one) and what keeps happening.
  Without --before and --after it reads {"before": "...", "after": "..."}
  from standard input, so no draft is written to a file.
tune-up-done: edits_since_tune_up back to 0, updated set to today, and the
  edit log trimmed to the last 20 summaries.
log-edit and tune-up-done take the session's date as --date 2026-11-16 or
  --now 2026-11-16T09:30:00 (the date part is used); without either, the
  computer's date.

Writes are whole-file and atomic (temp file, then swap), leave no lock files
or backup copies of the edit log or the voice file, and never go inside the
plugin folder. Files are read as UTF-8 (with or without a byte-order mark)
or Windows-1252.

Exit codes: 0 done (check: the file is clean), 1 something is wrong (check:
the problems are listed), 2 bad arguments.
"""

import argparse
import csv
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import paths, voice  # noqa: E402
from insured_os.records import read_frontmatter  # noqa: E402

STATE_REL = Path("skill-state") / "brand-voice"
EDITS_FILE = "edits.jsonl"
VOICE_REL = Path("agent") / "brand-voice.md"
TUNE_UP_AT = 3
KEEP_AFTER_TUNE_UP = 20   # edit summaries kept in the log after a tune-up
MAX_EDITS = 50            # edit summaries kept at most, tune-up or not
CHANNELS = ("email", "text", "linkedin", "facebook", "instagram", "social", "script", "voicemail", "letter",
            "whatsapp", "other")


class Problem(Exception):
    """Something that stops the run. The message is plain words. Exit 1."""


class UsageProblem(Problem):
    """The command was given something it can't use. Exit 2."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


# ------------------------------------------------------------------ folders and files


def _data_folder(arg, required):
    if arg:
        target = Path(arg).expanduser()
        if not target.is_dir():
            raise UsageProblem("There's no folder at %s." % target)
        if paths.is_inside_plugin(target):
            raise Problem("That folder is inside the plugin, and Insured OS never saves there. "
                          "Use the agent's data folder.")
        if required and not paths.looks_like_data_folder(target) and not (target / VOICE_REL).is_file():
            raise Problem("%s isn't an Insured OS folder (no settings.json and no agent/brand-voice.md), "
                          "so I didn't change anything. Use the agent's data folder." % target)
        return target
    try:
        found = paths.find_data_folder()
    except Exception:
        found = None
    if found is None and required:
        raise Problem("I can't find your Insured OS folder yet. Run setup to make it, "
                      "or pass --data-dir with the folder.")
    return found


def _profiles(data_dir, voice_file=None):
    out = []
    if data_dir:
        out.append(Path(data_dir) / "agent" / "profile.md")
    if voice_file and voice_file != "-":
        out.append(Path(voice_file).expanduser().resolve().parent / "profile.md")
    return out


def _profile(data_dir, voice_file=None):
    for p in _profiles(data_dir, voice_file):
        if p.is_file():
            try:
                return read_frontmatter(p)
            except Exception:
                return {}
    return {}


def _own_domains(data_dir, extra, voice_file=None):
    own = list(extra or [])
    profile = _profile(data_dir, voice_file)
    if profile:
        try:
            own += voice.own_domains_from_profile(profile)
        except Exception:
            pass
    return own


class _Context(object):
    """What the scrubber needs: the agent's own domains and names (kept) and
    the names on file (scrubbed)."""

    def __init__(self, args, data_dir, voice_file=None):
        self.own = _own_domains(data_dir, getattr(args, "own_domain", None), voice_file)
        profile = _profile(data_dir, voice_file)
        # The agent's own name, agency and goes_by stay anywhere; the short
        # forms of their first name (Michael: Mike) stay where they sign or
        # introduce themselves.
        self.keep = voice.own_names_from_profile(profile)
        self.signoff_ok = voice.signoff_names_from_profile(profile)
        names = []
        if data_dir and not getattr(args, "no_names_on_file", False):
            names = voice.names_on_file(data_dir)
        self.names_re = voice.names_regex(names, self.keep) if names else None

    def scrub(self, text, trace=None):
        return voice.scrub(text, self.own, keep=self.keep, names_re=self.names_re, signoff_ok=self.signoff_ok,
                           trace=trace)


def _decode(data, where):
    if b"\x00" in data[:4096]:
        raise UsageProblem("%s isn't plain text." % where)
    return voice.decode_text(data)


def _read_input(where):
    if where in (None, "-"):
        stream = getattr(sys.stdin, "buffer", None)
        if stream is None:
            return sys.stdin.read().lstrip("\ufeff")
        return _decode(stream.read(), "Standard input")
    p = Path(where).expanduser()
    if not p.is_file():
        raise UsageProblem("There's no file at %s." % p)
    return _decode(p.read_bytes(), str(p))


def _read_file(path):
    return voice.read_text_file(path)


def _write(path, text):
    p = Path(path).expanduser()
    if paths.is_inside_plugin(p):
        raise Problem("Insured OS never saves inside the plugin folder. Pick a spot in the agent's data folder.")
    paths.write_text_safely(p, text)
    return p


def _write_private(path, text):
    """_write, then drop the .<name>.bak an in-place save keeps (a Cowork
    folder that can't swap files), so no older copy stays behind."""
    p = _write(path, text)
    bak = paths.backup_path(p)
    if bak.exists():
        try:
            bak.unlink()
        except OSError:
            try:
                with open(str(bak), "wb"):
                    pass
            except OSError:
                pass
    return p


def _print(obj, as_json, plain):
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        print(plain)


# ------------------------------------------------------------------ scrub


def cmd_scrub(args):
    data_dir = _data_folder(args.data_dir, required=False)
    ctx = _Context(args, data_dir)
    text = _read_input(args.input)
    if args.email:
        text = voice.strip_quoted_samples(text)
    clean = ctx.scrub(text)
    changed = sum(1 for a, b in zip(text.splitlines(), clean.splitlines()) if a != b)
    if args.out:
        _write(args.out, clean)
        _print({"saved": str(args.out), "lines_changed": changed}, args.json,
               "Saved the scrubbed text. %d line%s changed." % (changed, "" if changed == 1 else "s"))
    elif args.json:
        print(json.dumps({"text": clean, "lines_changed": changed}, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(clean if clean.endswith("\n") or not clean else clean + "\n")
    return 0


# ------------------------------------------------------------------ extract

_SKIP_KEYS = {"title", "uri", "url", "href", "name", "timestamp", "creation_timestamp", "update_timestamp",
              "comments", "comment", "author", "tags", "tagged_users", "place", "coordinates", "media_metadata",
              "external_context", "source", "backup_uri", "cross_post_source", "fbid", "id", "date",
              "sharelink", "sharedurl", "mediaurl", "visibility", "interesting_geo"}


class _TextOnly(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        if tag in ("p", "br", "div", "li", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_text(html):
    p = _TextOnly()
    p.feed(html)
    text = "".join(p.parts)
    return "\n".join(l.strip() for l in text.splitlines() if l.strip())


class _Source(object):
    """A file to read: on disk, inside a folder, or inside a zip."""

    def __init__(self, name, reader):
        self.name = name.replace("\\", "/")
        self.base = self.name.rsplit("/", 1)[-1]
        self._reader = reader

    def text(self):
        data = self._reader()
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("cp1252", errors="replace")


def _sources(path):
    p = Path(path).expanduser()
    if p.is_file() and p.suffix.lower() == ".zip":
        try:
            zf = zipfile.ZipFile(str(p))
        except zipfile.BadZipFile:
            raise Problem("%s isn't a zip file I can open." % p.name)
        out = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            out.append(_Source(info.filename, (lambda n=info.filename: zf.read(n))))
        return out
    if p.is_file():
        return [_Source(p.name, p.read_bytes)]
    if p.is_dir():
        out = []
        for root, _dirs, files in os.walk(str(p)):
            for f in files:
                full = Path(root) / f
                rel = full.relative_to(p).as_posix()
                out.append(_Source(rel, full.read_bytes))
        return out
    raise Problem("There's nothing at %s." % p)


_FB_NAME = re.compile(r"^your_posts.*\.json$", re.I)
_IG_NAME = re.compile(r"^posts_\d+\.json$", re.I)


def _kind_of(src):
    low = src.name.lower()
    if src.base.lower() == "shares.csv":
        return "linkedin"
    if src.base.lower().endswith((".html", ".htm")) and "articles" in low:
        return "linkedin-article"
    if _FB_NAME.match(src.base):
        return "facebook"
    if _IG_NAME.match(src.base):
        return "instagram"
    return ""


def _longest_strings(obj, skip_keys, out, key=None):
    if isinstance(obj, str):
        if key is None or key.lower() not in skip_keys:
            out.append((key or "", obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in skip_keys:
                continue
            _longest_strings(v, skip_keys, out, str(k))
    elif isinstance(obj, list):
        for v in obj:
            _longest_strings(v, skip_keys, out, key)


def _fallback_from_items(items, skip_keys):
    """For each item, its longest text value. Returns (texts, key used most)."""
    texts, keys = [], []
    for item in items:
        found = []
        _longest_strings(item, skip_keys, found)
        found = [(k, v) for k, v in found if not re.match(r"^\s*(https?://|www\.)", v) and len(v.split()) >= 2]
        if found:
            k, v = max(found, key=lambda kv: len(kv[1]))
            texts.append(v)
            keys.append(k)
    common = max(set(keys), key=keys.count) if keys else ""
    return texts, common


def _items_of(data, prefer_keys=()):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in prefer_keys:
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return [x for x in v if isinstance(x, dict)]
    return []


def _fix_all(obj):
    if isinstance(obj, str):
        return voice.fix_mojibake(obj)
    if isinstance(obj, list):
        return [_fix_all(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _fix_all(v) for k, v in obj.items()}
    return obj


def _read_linkedin_csv(src):
    rows = list(csv.DictReader(io.StringIO(src.text())))
    if not rows:
        return [], "ShareCommentary", False
    header = {(h or "").strip(): h for h in rows[0].keys()}
    if "ShareCommentary" in header:
        col = header["ShareCommentary"]
        return [r.get(col) or "" for r in rows], "ShareCommentary", False
    best, best_len = None, -1.0
    for h in rows[0].keys():
        if h is None or h.strip().lower() in _SKIP_KEYS:
            continue
        vals = [r.get(h) or "" for r in rows]
        vals = [v for v in vals if not re.match(r"^\s*(https?://|www\.)", v)]
        avg = sum(len(v) for v in vals) / float(len(rows))
        if avg > best_len:
            best, best_len = h, avg
    if best is None:
        return [], "", True
    return [r.get(best) or "" for r in rows], best.strip(), True


def _read_facebook(src):
    data = _fix_all(json.loads(src.text()))
    items = _items_of(data, ("status_updates", "posts"))
    texts = []
    for item in items:
        for d in item.get("data") or []:
            if isinstance(d, dict) and isinstance(d.get("post"), str):
                texts.append(d["post"])
    if texts:
        return texts, "data[].post", False
    texts, key = _fallback_from_items(items, _SKIP_KEYS)
    return texts, key, True


def _read_instagram(src):
    data = _fix_all(json.loads(src.text()))
    items = _items_of(data, ("ig_posts", "posts", "media"))
    texts = []
    used = []
    for item in items:
        top = item.get("title") if isinstance(item.get("title"), str) else ""
        if top.strip():
            texts.append(top)
            used.append("title")
            continue
        for m in item.get("media") or []:
            if isinstance(m, dict) and isinstance(m.get("title"), str) and m["title"].strip():
                texts.append(m["title"])
                used.append("media[].title")
                break
    if texts:
        order = [f for f in ("media[].title", "title") if f in used]
        return texts, " and ".join(order), False
    skip = set(_SKIP_KEYS)
    skip.discard("title")
    texts, key = _fallback_from_items(items, skip)
    return texts, key, True


def _read_article(src):
    return [_html_text(src.text())], "Articles HTML", False


def _sniff_kind(src):
    base = src.base.lower()
    if base.endswith(".csv"):
        return "linkedin"
    if base.endswith((".html", ".htm")):
        return "linkedin-article"
    if base.endswith(".json"):
        try:
            items = _items_of(json.loads(src.text()))
        except ValueError:
            return ""
        if any("media" in i for i in items):
            return "instagram"
        if any("data" in i for i in items):
            return "facebook"
        return "facebook" if items else ""
    return ""


READERS = {"linkedin": _read_linkedin_csv, "linkedin-article": _read_article, "facebook": _read_facebook,
           "instagram": _read_instagram}


def extract(path, kind="auto", own_domains=None, scrubber=None):
    """The agent's own post text from an export, scrubbed. Returns a dict."""
    srcs = _sources(path)
    chosen = []
    for s in srcs:
        k = _kind_of(s)
        if not k:
            continue
        if kind in ("auto", None) or k == kind or (kind == "linkedin" and k == "linkedin-article"):
            chosen.append((s, k))
    if not chosen and len(srcs) == 1:
        k = kind if kind not in ("auto", None) else _sniff_kind(srcs[0])
        if k:
            chosen = [(srcs[0], k)]
    if not chosen:
        want = {"linkedin": "Shares.csv", "facebook": "your_posts_1.json",
                "instagram": "posts_1.json"}.get(kind, "Shares.csv, your_posts_1.json or posts_1.json")
        raise Problem("I couldn't find the posts file in that export. Look for %s inside it." % want)
    samples, files, fields, notes = [], [], [], []
    fallback = False
    kinds = []
    raw_count = 0
    for src, k in chosen:
        try:
            texts, field, fb = READERS[k](src)
        except (ValueError, KeyError) as exc:
            notes.append("I couldn't read %s (%s), so I left it out." % (src.name, exc.__class__.__name__))
            continue
        files.append(src.name)
        kinds.append("linkedin" if k == "linkedin-article" else k)
        if field and field not in fields:
            fields.append(field)
        if fb:
            fallback = True
            expected = {"linkedin": "ShareCommentary", "facebook": "data[].post",
                        "instagram": "media[].title or title"}.get(k, "the post text")
            notes.append("%s has no %s field, so I used the longest text field instead: %s."
                         % (src.base, expected, field or "none found"))
        for t in texts:
            raw_count += 1
            t = (t or "").strip()
            if not t:
                continue
            clean = (scrubber(t) if scrubber else voice.scrub(t, own_domains)).strip()
            if clean and clean not in samples:
                samples.append(clean)
    words = sum(len(voice.words_of(s)) for s in samples)
    kinds_out = sorted(set(kinds))
    return {"kind": kinds_out[0] if len(kinds_out) == 1 else ",".join(kinds_out), "files": files,
            "field": ", ".join(fields), "fallback": fallback, "count": len(samples),
            "skipped": raw_count - len(samples), "words": words, "notes": notes, "samples": samples}


def cmd_extract(args):
    data_dir = _data_folder(args.data_dir, required=False)
    ctx = _Context(args, data_dir)
    result = extract(args.file, args.kind, ctx.own, scrubber=ctx.scrub)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for n in result["notes"]:
            sys.stderr.write(n + "\n")
        sys.stderr.write("%d post%s from %s, field %s, %d words.\n"
                         % (result["count"], "" if result["count"] == 1 else "s", ", ".join(result["files"]),
                            result["field"] or "none", result["words"]))
        print("\n---\n".join(result["samples"]))
    return 0


# ------------------------------------------------------------------ stats


def _samples_from_text(text):
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, dict) and isinstance(data.get("samples"), list):
                return [str(s) for s in data["samples"]]
        except ValueError:
            pass
    return voice.split_samples(text)


def cmd_stats(args):
    samples = []
    where = args.input
    if where not in (None, "-") and Path(where).expanduser().is_dir():
        for f in sorted(Path(where).expanduser().rglob("*")):
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in (".txt", ".md", ".json", ".eml"):
                samples += _samples_from_text(_read_file(f))
    else:
        samples = _samples_from_text(_read_input(where))
    # Scrub first, so a greeting or sign-off never carries a client's name ("Hi [name],").
    ctx = _Context(args, _data_folder(args.data_dir, required=False))
    samples = [ctx.scrub(voice.strip_quoted(x)) for x in samples]
    result = voice.style_stats(samples, keep=ctx.keep, signoff_ok=ctx.signoff_ok)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        lines = ["%s: %s" % (k, json.dumps(v, ensure_ascii=False)) for k, v in result.items()]
        print("\n".join(lines))
    return 0


# ------------------------------------------------------------------ strength


def cmd_strength(args):
    if not args.sources and not args.file:
        raise UsageProblem("Give --sources (like gmail,linkedin) or --file with the voice file.")
    sources = []
    if args.file:
        parsed = voice.parse_voice_file(args.file)
        if not parsed["exists"]:
            raise Problem("There's no voice file at %s." % args.file)
        fm_sources = parsed["frontmatter"].get("sources")
        if isinstance(fm_sources, list):
            sources += fm_sources
        elif isinstance(fm_sources, str) and fm_sources.strip():
            sources += [s for s in re.split(r"[,\s]+", fm_sources) if s]
    if args.sources:
        sources += [s for s in re.split(r"[,\s]+", args.sources) if s]
    sources = voice.normalize_sources(sources)
    unknown = [s for s in sources if s not in voice.SOURCES]
    if unknown:
        raise UsageProblem("I don't know these sources: %s. The sources are: %s."
                           % (", ".join(unknown), ", ".join(voice.SOURCES)))
    label = voice.strength_for(sources, args.words)
    result = {"strength": label, "sources": sources, "kinds": voice.real_kinds(sources), "words": args.words,
              "next": voice.what_raises(sources, args.words)}
    if args.save:
        if not args.file:
            raise UsageProblem("--save needs --file, the voice file to save the label in.")
        p = Path(args.file).expanduser()
        if paths.is_inside_plugin(p):
            raise Problem("That file is inside the plugin, and Insured OS never saves there.")
        text = _read_file(p)
        _write_private(p, voice.set_frontmatter_values(text, {"strength": label}))
        result["saved"] = True
    _print(result, args.json, label)
    return 0


# ------------------------------------------------------------------ check

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Sections where a line that opens with "Name," is talking to a person.
_MESSAGE_SECTIONS = ("Three example messages in my voice", "By channel", "In Spanish")
_OPENS_WITH_NAME = re.compile(r"^\s*(?:[-*>]\s*|\d{1,2}[.)]\s*)?[\"'“]?(" + voice._CAP_WORD + r")\s*,")


def _valid_date(value):
    if not _DATE.match(value):
        return False
    try:
        date(int(value[:4]), int(value[5:7]), int(value[8:10]))
        return True
    except ValueError:
        return False


def _section_of_lines(text):
    """For each line of the file (1-based), the "## " section it sits in."""
    out, current = {}, ""
    for no, line in enumerate(text.splitlines(), 1):
        if line.startswith("## ") and not line.startswith("###"):
            current = line[3:].strip()
        out[no] = current
    return out


def _personal_detail_problems(raw, ctx):
    """Every line of the file (frontmatter aside) that holds a personal
    detail, by the scrubber with the names on file, plus example lines that
    open by calling someone by name. Each problem names the line and the kind
    of detail (a name on file, a date ...) and shows what the line would
    become with placeholders; it never repeats the detail itself."""
    lines = raw.splitlines()
    fm_end = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                fm_end = i + 1
                break
    problems = []
    keep = {k.lower() for k in ctx.keep} | {k.lower() for k in ctx.signoff_ok}
    sections = _section_of_lines(raw)
    for no, line in enumerate(lines, 1):
        if no <= fm_end:
            m = re.match(r"^([A-Za-z_][\w\-]*)\s*:", line)
            nested = line[:1] in (" ", "\t", "-")
            if (m and m.group(1) in voice.FRONTMATTER_KEYS) or nested or line.strip() in ("---", "") \
                    or line.lstrip().startswith("#"):
                continue
        trace = []
        after = ctx.scrub(line, trace=trace)
        kinds = list(trace)
        if after == unicodedata.normalize("NFC", line):
            kinds = []
        elif not kinds:
            kinds = ["first"]
        if not kinds and sections.get(no) in _MESSAGE_SECTIONS:
            m = _OPENS_WITH_NAME.match(line)
            if m:
                word = m.group(1).lower().replace("’", "'")
                if word not in voice._NOT_NAME_WORDS and word not in keep and not word.endswith("ly"):
                    kinds = ["vocative"]
                    after = line[:m.start(1)] + "[name]" + line[m.end(1):]
        if kinds:
            becomes = after.strip()
            if len(becomes) > 160:
                becomes = becomes[:157].rstrip() + "..."
            problems.append("Line %d of the text looks like it holds a personal detail (%s). Write it fresh "
                            "without it, or use a placeholder like [name]. With placeholders it would read: \"%s\""
                            % (no, "; ".join(voice.KIND_WORDS.get(k, k) for k in kinds), becomes))
    return problems


def check_voice_text(raw, ctx):
    """Problems (they fail the check) and notes (they don't) for one voice file's text."""
    problems, notes = [], []
    parsed = voice.parse_voice_text(raw)
    fm = parsed["frontmatter"]
    if not parsed["has_frontmatter"]:
        problems.append("The file has no frontmatter (the --- block at the top).")
    for key in voice.FRONTMATTER_KEYS:
        if key not in fm:
            problems.append("The frontmatter is missing %s." % key)
    if fm.get("name") not in (None, "brand-voice") and "name" in fm:
        problems.append("name should be brand-voice.")
    strength = str(fm.get("strength") or "").strip()
    if "strength" in fm and strength not in voice.STRENGTHS:
        problems.append("strength is %s; it should be starter, good or strong (ios_voice.py strength works it out)."
                        % (repr(strength) if strength else "blank"))
    sources = fm.get("sources")
    if "sources" in fm:
        if not isinstance(sources, list):
            problems.append("sources should be a list, like [gmail, linkedin].")
        else:
            norm = voice.normalize_sources(sources)
            bad = [x for x in norm if x not in voice.SOURCES]
            if bad:
                problems.append("sources has ones I don't know: %s." % ", ".join(bad))
            if not norm:
                problems.append("sources is empty. Name where the voice came from (picker, samples, gmail ...).")
            if strength in voice.STRENGTHS:
                best = voice.strength_for(norm, 10 ** 9)
                if voice.STRENGTHS.index(strength) > voice.STRENGTHS.index(best):
                    problems.append("strength says %s, but these sources can make it %s at most." % (strength, best))
    langs = fm.get("languages")
    if "languages" in fm and not (isinstance(langs, list) and langs):
        problems.append("languages should be a list, like [en] or [en, es].")
    settings = fm.get("settings")
    if "settings" in fm:
        if not isinstance(settings, dict):
            problems.append("settings should hold warmth, length, energy, directness, humor and story.")
        else:
            for key, allowed in voice.SETTING_VALUES.items():
                val = str(settings.get(key) or "").strip()
                if not val:
                    problems.append("settings.%s is blank (one of: %s)." % (key, ", ".join(allowed)))
                elif val not in allowed:
                    problems.append("settings.%s is %s; it should be one of: %s." % (key, val, ", ".join(allowed)))
    for key in ("approved", "updated"):
        val = str(fm.get(key) or "").strip()
        if val and not _valid_date(val):
            problems.append("%s should be a date like 2026-11-16, or blank." % key)
    edits = fm.get("edits_since_tune_up")
    if "edits_since_tune_up" in fm and not re.match(r"^\d+$", str(edits).strip()):
        problems.append("edits_since_tune_up should be a whole number (0 or more).")
    sections = parsed["sections"]
    for h in voice.VOICE_HEADINGS:
        if h not in sections:
            problems.append('The heading "## %s" is missing.' % h)
    for h in voice.VOICE_HEADINGS[:2]:
        if h in sections and not sections[h].strip():
            problems.append('"## %s" is empty.' % h)
    never = sections.get("Things I never say", "")
    if not re.search(r"(?im)^\s*[-*]\s*no emojis\b", never):
        problems.append('"Things I never say" needs the line "No emojis".')
    if "guaranteed approval" not in never.lower():
        problems.append('"Things I never say" needs the line about pressure and "guaranteed approval".')
    examples = sections.get("Three example messages in my voice", "")
    filled = [l for l in examples.splitlines() if re.match(r"^\s*\d+\.\s*\S", l)]
    if "Three example messages in my voice" in sections and len(filled) < 3:
        problems.append("There should be three example messages; %d %s filled in."
                        % (len(filled), "is" if len(filled) == 1 else "are"))
    if "By channel" not in sections:
        notes.append('There\'s no "## By channel" section; drafts use the channel defaults.')
    if isinstance(langs, list) and "es" in [str(x).lower() for x in langs]:
        if not sections.get("In Spanish", "").strip():
            problems.append('languages has es, so "## In Spanish" needs to say how the voice carries over.')
    if voice.has_emoji(raw):
        problems.append("The file has %d emoji character%s; take them out."
                        % (max(voice.emoji_count(raw), 1), "" if voice.emoji_count(raw) == 1 else "s"))
    problems += _personal_detail_problems(raw, ctx)
    return problems, notes


def check_voice_file(path, own_domains=None, ctx=None):
    """check_voice_text() for a file on disk."""
    p = Path(path)
    if not p.is_file():
        return ["There's no voice file at %s." % path], []
    if ctx is None:
        ctx = _Context(argparse.Namespace(own_domain=own_domains, no_names_on_file=True), None, str(p))
    return check_voice_text(_read_file(p), ctx)


def _check_data_folder(args, voice_file):
    """The data folder the names on file come from: --data-dir, else the
    folder the voice file sits in (<data folder>/agent/brand-voice.md), else
    the one Insured OS finds."""
    if args.data_dir:
        return _data_folder(args.data_dir, required=False)
    if voice_file and voice_file != "-":
        parent = Path(voice_file).expanduser().resolve().parent
        if parent.name == "agent":
            return parent.parent
    return _data_folder(None, required=False)


def _check_result(problems, notes, where):
    result = {"ok": not problems, "problems": problems, "notes": notes, "file": where}
    plain = "The voice file is clean." if not problems else (
        "The voice file needs a fix:\n" + "\n".join("- " + x for x in problems))
    return result, plain


def cmd_check(args):
    data_dir = _check_data_folder(args, args.file)
    ctx = _Context(args, data_dir, voice_file=args.file)
    if args.file == "-":
        raw = _read_input("-")
        if not raw.strip():
            raise UsageProblem("Send the voice file's text on standard input.")
        problems, notes = check_voice_text(raw, ctx)
    else:
        problems, notes = check_voice_file(args.file, ctx=ctx)
    result, plain = _check_result(problems, notes, "standard input" if args.file == "-" else str(args.file))
    if notes and not args.json:
        plain += "\n" + "\n".join("Note: " + n for n in notes)
    _print(result, args.json, plain)
    return 0 if not problems else 1


# ------------------------------------------------------------------ save


def _examples_without_name(raw):
    """The numbers (1, 2, 3) of the filled example messages that hold no [name]."""
    examples = voice.parse_voice_text(raw)["sections"].get("Three example messages in my voice", "")
    out = []
    for line in examples.splitlines():
        m = re.match(r"^\s*(\d+)\.\s*(\S.*)$", line)
        if m and "[name]" not in m.group(2).lower():
            out.append(int(m.group(1)))
    return out


# A tune-up changes one line of the voice, never who approved it, when, or how strong it is. These keys are
# copied from the file on disk, whatever the new text says; tune-up-done sets updated and the edit count.
TUNE_UP_KEEPS = ("name", "voice_version", "strength", "sources", "languages", "approved", "updated",
                 "edits_since_tune_up")


def _fm_split(text):
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, lines
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i], lines[i + 1:]
    return None, lines


def _top_key_lines(fm_lines):
    """{key: [its line plus any indented lines under it]} for top-level frontmatter keys."""
    out, key = {}, None
    for line in fm_lines:
        m = re.match(r"^([A-Za-z_][\w\-]*)\s*:", line)
        if m:
            key = m.group(1)
            out[key] = [line]
        elif key is not None and (line.startswith((" ", "\t")) or not line.strip()):
            out[key].append(line)
    return out


def _keep_for_tune_up(old_text, new_text):
    """The new voice text with TUNE_UP_KEEPS put back from the old file, the keys that had to be put back,
    and the body lines that changed (removed with "-", added with "+")."""
    old_fm, old_body = _fm_split(old_text)
    new_fm, new_body = _fm_split(new_text)
    if old_fm is None or new_fm is None:
        raise UsageProblem("Send the whole voice file, frontmatter included, on standard input.")
    old_keys, new_keys = _top_key_lines(old_fm), _top_key_lines(new_fm)
    kept = []
    for key in TUNE_UP_KEEPS:
        if key in old_keys and new_keys.get(key) != old_keys[key]:
            kept.append(key)
    order = list(new_keys) + [k for k in TUNE_UP_KEEPS if k in old_keys and k not in new_keys]
    out_fm = []
    for key in order:
        out_fm += old_keys[key] if key in TUNE_UP_KEEPS and key in old_keys else new_keys[key]
    import difflib
    changed = [d for d in difflib.unified_diff(old_body, new_body, lineterm="", n=0)
               if d[:1] in "+-" and not d.startswith(("+++", "---"))]
    raw = "\n".join(["---"] + out_fm + ["---"] + new_body)
    return raw, kept, changed[:20]


def cmd_save(args):
    data_dir = _data_folder(args.data_dir, required=True)
    vf = _voice_path(data_dir, args.voice_file)
    if paths.is_inside_plugin(vf):
        raise Problem("That file is inside the plugin, and Insured OS never saves there.")
    raw = _read_input("-")
    if not raw.strip():
        raise UsageProblem("Send the whole voice file on standard input (a heredoc), not a file.")
    result = {}
    if getattr(args, "tune_up", False):
        if args.words is not None:
            raise UsageProblem("A tune-up keeps the strength as it is: leave out --words.")
        if not vf.is_file():
            raise Problem("There's no voice file at %s yet, so there's nothing to tune up." % vf)
        raw, kept, changed = _keep_for_tune_up(_read_file(vf), raw)
        result.update({"tune_up": True, "kept_from_file": kept, "lines_changed": changed})
    fm = voice.parse_voice_text(raw)["frontmatter"]
    problems = []
    if not _valid_date(str(fm.get("approved") or "").strip()):
        problems.append("approved is blank. Save only after the agent says it sounds like them, with approved "
                        "set to that day.")
    sources = fm.get("sources") if isinstance(fm.get("sources"), list) else []
    sources = voice.normalize_sources(sources)
    if args.words is not None:
        if args.words < 0:
            raise UsageProblem("--words should be 0 or more.")
        label = voice.strength_for(sources, args.words)
        raw = voice.set_frontmatter_values(raw, {"strength": label})
        result.update({"strength": label, "words": args.words, "next": voice.what_raises(sources, args.words)})
    ctx = _Context(args, data_dir, voice_file=str(vf))
    more, notes = check_voice_text(raw, ctx)
    problems += more
    no_name = _examples_without_name(raw)
    result["examples_without_name"] = no_name
    if getattr(args, "examples_say_name", False):
        for n in no_name:
            problems.append("Example %d doesn't address the reader with [name]. This voice uses first names, so "
                            "every example to one person carries [name] (\"Hi [name], ...\", \"... see you Friday, "
                            "[name]?\")." % n)
    result.update({"ok": not problems, "saved": False, "problems": problems, "notes": notes, "file": str(vf)})
    if problems:
        _print(result, args.json, "Nothing was saved. The voice file needs a fix:\n"
               + "\n".join("- " + x for x in problems))
        return 1
    if not raw.endswith("\n"):
        raw += "\n"
    _write_private(vf, raw)
    result["saved"] = True
    plain = "Saved the voice file. It's clean."
    if result.get("tune_up"):
        plain += " Tune-up: %d line(s) changed." % len(result["lines_changed"])
        if result["kept_from_file"]:
            plain += " Kept as they were: %s." % ", ".join(result["kept_from_file"])
    if "strength" in result:
        plain += " Strength: %s. %s" % (result["strength"], result["next"])
    _print(result, args.json, plain)
    return 0


# ------------------------------------------------------------------ edits and tune-ups


def _read_edits(state):
    f = state / EDITS_FILE
    out = []
    if f.is_file():
        for line in _read_file(f).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
    return out


def _since_tune_up(entries):
    last = -1
    for i, e in enumerate(entries):
        if e.get("type") == "tune_up":
            last = i
    return [e for e in entries[last + 1:] if e.get("type", "edit") == "edit"]


def _clean_entry(entry):
    """Only the summary is ever kept: older lines that still hold the full
    drafts lose them."""
    keep = {k: v for k, v in entry.items() if k in ("type", "date", "channel", "summary")}
    summ = keep.get("summary")
    if isinstance(summ, dict):
        keep["summary"] = voice.safe_summary(summ)
    return keep


def _keep_last_edits(entries, limit):
    """The entries from the limit-th newest edit on (tune-up lines among them kept)."""
    seen = 0
    for i in range(len(entries) - 1, -1, -1):
        if entries[i].get("type", "edit") == "edit":
            seen += 1
            if seen == limit:
                return entries[i:]
    return entries


def _save_edits(state, entries):
    text = "".join(json.dumps(_clean_entry(e), ensure_ascii=False) + "\n" for e in entries)
    _write_private(state / EDITS_FILE, text)


def _voice_path(data_dir, arg):
    return Path(arg).expanduser() if arg else Path(data_dir) / VOICE_REL


def _today(arg, now=None):
    """The session's date: --date, else the date part of --now, else the computer's date."""
    if arg and now and str(now).strip()[:10] != arg:
        raise UsageProblem("--date and --now name different days. Give one of them.")
    if not arg and now:
        arg = str(now).strip()[:10]
        if not _valid_date(arg):
            raise UsageProblem("--now should look like 2026-11-16 or 2026-11-16T09:30:00.")
    if arg:
        if not _valid_date(arg):
            raise UsageProblem("--date should look like 2026-11-16.")
        return arg
    return date.today().isoformat()


def cmd_log_edit(args):
    data_dir = _data_folder(args.data_dir, required=True)
    from insured_os import settings
    current = settings.load(data_dir)
    if not settings.preference_on(current, "voice_edit_logging"):
        _print({"logged": False, "tune_up_due": False}, args.json, "Voice edit logging is off.")
        return 0
    vf = _voice_path(data_dir, args.voice_file)
    if paths.is_inside_plugin(vf):
        raise Problem("That voice file is inside the plugin, and Insured OS never saves there. "
                      "Leave out --voice-file to use the one in the data folder.")
    today = _today(args.date, args.now)
    if args.before or args.after:
        if not (args.before and args.after):
            raise UsageProblem("Give both --before and --after, or neither (then send JSON on standard input).")
        before, after = _read_input(args.before), _read_input(args.after)
    else:
        try:
            data = json.loads(_read_input("-") or "{}")
        except ValueError:
            raise UsageProblem('Standard input should be JSON like {"before": "...", "after": "..."}.')
        if not isinstance(data, dict):
            raise UsageProblem('Standard input should be JSON like {"before": "...", "after": "..."}.')
        before, after = str(data.get("before") or ""), str(data.get("after") or "")
    if not before.strip() or not after.strip():
        raise UsageProblem("I need both the draft before the change and the version after it.")
    ctx = _Context(args, data_dir)
    b, a = ctx.scrub(before).strip(), ctx.scrub(after).strip()
    summary = voice.safe_summary(voice.edit_summary(b, a), ctx.keep)
    state = Path(data_dir) / STATE_REL
    entries = _read_edits(state)
    entries.append({"type": "edit", "date": today, "channel": args.channel, "summary": summary})
    entries = _keep_last_edits(entries, MAX_EDITS)
    _save_edits(state, entries)
    since = _since_tune_up(entries)
    counter = None
    note = ""
    if vf.is_file():
        parsed = voice.parse_voice_file(vf)
        try:
            counter = int(str(parsed["frontmatter"].get("edits_since_tune_up") or 0).strip()) + 1
        except ValueError:
            counter = 1
        _write_private(vf, voice.set_frontmatter_values(_read_file(vf), {"edits_since_tune_up": counter}))
    else:
        note = "There's no voice file yet, so only the edit log was updated."
    count = max(counter or 0, len(since))
    due = count >= TUNE_UP_AT and settings.preference_on(current, "voice_tune_up_offers")
    patterns = voice.edit_patterns(since)
    result = {"logged": True, "edits_since_tune_up": count, "tune_up_due": due, "patterns": patterns,
              "summary": summary["text"], "log": (STATE_REL / EDITS_FILE).as_posix()}
    if note:
        result["note"] = note
    plain = "Logged the edit (%s). %d edit%s since the last tune-up." % (
        summary["text"], count, "" if count == 1 else "s")
    if due:
        plain += " A tune-up is due"
        plain += (": " + "; ".join(patterns) + ".") if patterns else "."
    _print(result, args.json, plain)
    return 0


def cmd_tune_up_done(args):
    data_dir = _data_folder(args.data_dir, required=True)
    today = _today(args.date, args.now)
    vf = _voice_path(data_dir, args.voice_file)
    if paths.is_inside_plugin(vf):
        raise Problem("That voice file is inside the plugin, and Insured OS never saves there.")
    if not vf.is_file():
        raise Problem("There's no voice file at %s yet." % vf)
    _write_private(vf, voice.set_frontmatter_values(_read_file(vf), {"edits_since_tune_up": 0, "updated": today}))
    state = Path(data_dir) / STATE_REL
    entries = [e for e in _read_edits(state) if e.get("type", "edit") == "edit"][-KEEP_AFTER_TUNE_UP:]
    entries.append({"type": "tune_up", "date": today})
    _save_edits(state, entries)
    _print({"edits_since_tune_up": 0, "updated": today, "summaries_kept": len(entries) - 1}, args.json,
           "Tune-up saved. The edit count is back to 0, updated %s." % today)
    return 0


# ------------------------------------------------------------------ main


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", help="the data folder (default: the one Insured OS finds)")
    common.add_argument("--json", action="store_true", help="print JSON")
    common.add_argument("--own-domain", action="append", default=[], metavar="DOMAIN",
                        help="a website domain of the agent's own, so its links are kept")
    common.add_argument("--no-names-on-file", action="store_true",
                        help="don't read the names on file in the data folder (for tests)")
    parser = _Parser(description="The Insured OS brand voice tool.")
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)

    p = sub.add_parser("scrub", parents=[common], help="replace personal details with placeholders")
    p.add_argument("--in", dest="input", help="the text file (default: standard input)")
    p.add_argument("--out", help="save the scrubbed text here (default: print it)")
    p.add_argument("--email", action="store_true",
                   help="sent email: drop quoted replies (> lines, and everything after \"On ... wrote:\") first")
    p.set_defaults(func=cmd_scrub)

    p = sub.add_parser("extract", parents=[common], help="the agent's own posts from a social data export")
    p.add_argument("--file", required=True, help="the export: a file, an unzipped folder or the .zip")
    p.add_argument("--kind", default="auto", choices=["auto", "linkedin", "facebook", "instagram"])
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("stats", parents=[common], help="style numbers from the agent's own samples")
    p.add_argument("--in", dest="input", help="a file or folder of samples (default: standard input)")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("strength", parents=[common], help="starter, good or strong")
    p.add_argument("--sources", help="comma list, like gmail,linkedin")
    p.add_argument("--file", help="the voice file (its sources are used)")
    p.add_argument("--words", type=int, default=0, help="words of the agent's own writing read")
    p.add_argument("--save", action="store_true", help="with --file: save the label in the file")
    p.set_defaults(func=cmd_strength)

    p = sub.add_parser("check", parents=[common], help="check the voice file")
    p.add_argument("--file", required=True, help="agent/brand-voice.md, or - for standard input")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("save", parents=[common],
                       help="check the voice file on standard input and save it only if it's clean")
    p.add_argument("--words", type=int, help="words of the agent's own writing read (sets the strength)")
    p.add_argument("--voice-file", help="where to save (default: agent/brand-voice.md in the data folder)")
    p.add_argument("--examples-say-name", action="store_true",
                   help="refuse the file if an example message holds no [name] (for a voice that uses first names)")
    p.add_argument("--tune-up", action="store_true",
                   help="a tune-up: keep name, version, strength, sources, languages, approved, updated and the "
                        "edit count exactly as they are in the saved file, and list the lines that changed")
    p.set_defaults(func=cmd_save)

    p = sub.add_parser("log-edit", parents=[common], help="log a change the agent made to a draft")
    p.add_argument("--before", help="the draft as written")
    p.add_argument("--after", help="the draft as the agent changed it")
    p.add_argument("--channel", required=True, choices=CHANNELS, metavar="CHANNEL",
                   help="one of: " + ", ".join(CHANNELS))
    p.add_argument("--voice-file", help="the voice file (default: agent/brand-voice.md in the data folder)")
    p.add_argument("--date", help="the date to record (default: today)")
    p.add_argument("--now", help="the session's date and time, like 2026-11-16T09:30:00 (its date is recorded)")
    p.set_defaults(func=cmd_log_edit)

    p = sub.add_parser("tune-up-done", parents=[common], help="reset the edit count after a tune-up")
    p.add_argument("--voice-file", help="the voice file (default: agent/brand-voice.md in the data folder)")
    p.add_argument("--date", help="the date to record (default: today)")
    p.add_argument("--now", help="the session's date and time, like 2026-11-16T09:30:00 (its date is recorded)")
    p.set_defaults(func=cmd_tune_up_done)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        sys.stderr.write("Tell me what to do: scrub, extract, stats, strength, check, save, log-edit or "
                         "tune-up-done.\n")
        return 2
    try:
        return args.func(args)
    except UsageProblem as exc:
        sys.stderr.write(str(exc) + "\nTry --help to see what this can do.\n")
        return 2
    except Problem as exc:
        sys.stderr.write(str(exc) + "\n")
        return 1
    except OSError as exc:
        sys.stderr.write("I couldn't read or save a file (%s). Check the folder isn't read-only, "
                         "and close the file if it's open in another program.\n" % exc.__class__.__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
