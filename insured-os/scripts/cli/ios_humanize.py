"""Check that a draft reads like a person wrote it, and that a rewrite kept every locked part.

Run through the launcher from the plugin root:
    scripts/run scripts/cli/ios_humanize.py check --text <file> [--original <file>]
        [--channel email|text|linkedin|social|script|letter] [--voice <agent/brand-voice.md>]
        [--data-dir <data folder>] [--disclaimers <file>] [--empty-after] [--lang en|es] [--json]

--text is the draft to check ("-" reads it from standard input). With
--original, every locked part of the original is listed with whether the
draft still has it exactly: numbers (in digits, and spelled out before a
unit like "ten years"), money, percentages, dates and weekdays, times,
phone numbers, emails, links, the opt-out line ("Reply STOP to opt out"),
disclaimers and disclosures (lines that look like one, even wrapped over
two lines), license numbers, carrier names, people's names (the greeting
name, a name after Mr./Mrs./Sra.), the signature block after a sign-off
like "Thanks,", and anything between quote marks.

--data-dir adds what's in the agent's data folder: every disclaimer in
agent/disclaimers.md and in the "Disclaimers I'm required to use" part of
rules/compliance-profile.md is locked, sentence by sentence, wherever it
shows up in the original (with or without its final full stop, whatever the
quote marks); the names on file (households, leads, the CSV CRM, recruits,
team, the agent and agency) are locked too, matched with their capitals. A
name on file that's also an everyday word ("Will", "Hope", "Best") counts
only as a full name ("Will Best") or after a greeting ("Hi Will,"), and
greeting words like "Valued Client", "All" or "Team" are never names.
--disclaimers <file> adds the disclaimers in one more file (a table with a
Text column, a list, or one per line).

--empty-after overwrites both working files with nothing once they're
read, so no client words stay on disk. It only touches files inside a
folder named .humanize (the humanizer's working folder), and only after
every other option has been checked, so a typo doesn't cost the files.

The result:
  flags       each machine-sounding item, with its kind (stock_word,
              stock_phrase, em_dash, emoji, exclaim, rule_of_three,
              heading_in_message, hashtag_wall, title_case_line,
              flat_rhythm, voice_avoid) and the text. voice_avoid comes
              from the "Things I never say" list in the voice file, and
              the voice file's "Words and phrases I use" are never
              flagged. A whole line that is one of those phrases (the
              agent's sign-off, "Avery, Lone Star Legacy Planning"), or a
              line made only of the agent's own names and business name
              (from agent/profile.md, with --data-dir), gets no style flag
              at all. Nothing inside a locked part is flagged, because
              it can't be changed.
  locked      with --original: {kind, text, kept} for each locked item.
  locked_ok   false when any locked item is missing or changed.
  added       with --original: what the draft has that the original
              didn't: a new number, amount, percentage, date, weekday
              (also "Fri." or "jue."), relative day ("tomorrow", "next
              week", "mañana"), time, phone, email, link, carrier or name
              on file, a fact said more times than the original said it,
              or a claim or pressure word from the list in ai_tells.json
              ("guaranteed", "investment", "you'll qualify", "nothing to
              lose", "rate can never go up", "act now"). The agent's own
              phone, email or link from the voice file or profile may be
              added in a sign-off.
  changed     with --original: a value that moved (kind swapped): to
              another label ("premium" and "coverage"), another option,
              plan, person or carrier ("Option A", "the 10-year term",
              "Dana's", "Mutual of Omaha"),
              another period ("a month" to "a year"), or for a time,
              another day; a fact said fewer times (count); or a lost
              "not" (negation): the rewrite has fewer negations than the
              original ("isn't" and "is not" count the same, and set
              phrases like "no rush" or "don't hesitate" don't count), or
              a sentence kept its words but lost its "not". These catch
              the usual cases, not every possible one; the compliance
              check still runs last.
  length      words and characters, with a note when it's long for the
              channel (a text over about 320 characters, a LinkedIn post
              over about 1,300).
  ok          true when there are no flags, locked_ok is true, and
              nothing was added or changed.

Without --lang the language is worked out from the words. Spanish drafts
are checked against the Spanish list. The word lists live in
scripts/insured_os/ai_tells.json, shared with the skill's reference page.

Reads only the files it's given, never uses the network, and writes
nothing except emptying the working files when asked (--empty-after).
Files may be UTF-8 (with or without a byte-order mark) or Windows-1252.

Exit codes: 0 ok, 1 not ok yet (something flagged, a locked part lost, or
something added or changed), 2 a usage problem (a missing or empty file,
a bad option).
"""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin folder, even when run without the launcher

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from insured_os import humanize  # noqa: E402

WORK_FOLDER = ".humanize"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("That didn't work: %s\nTry --help to see what this can do.\n" % message)
        raise SystemExit(2)


class UsageProblem(Exception):
    """A file that can't be read. The message is plain words."""


def _decode(raw: bytes, what: str, where: str) -> str:
    if b"\x00" in raw:
        raise UsageProblem("The %s at %s isn't plain text." % (what, where))
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1252")
    except UnicodeDecodeError:
        raise UsageProblem("The %s at %s isn't plain text (UTF-8)." % (what, where))


def _read(path_arg: str, what: str) -> str:
    if path_arg == "-":
        data = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
        return _decode(data, what, "standard input")
    path = Path(path_arg).expanduser()
    if not path.is_file():
        raise UsageProblem("I couldn't find the %s file at %s." % (what, path))
    try:
        return _decode(path.read_bytes(), what + " file", str(path))
    except OSError as exc:
        raise UsageProblem("I couldn't read the %s file at %s (%s)." % (what, path, exc.strerror or exc))


def _empty_working_files(paths) -> list:
    """Overwrite each working file with nothing. Only files in a .humanize folder."""
    skipped = []
    for p in paths:
        if not p or p == "-":
            continue
        path = Path(p).expanduser()
        if path.parent.name != WORK_FOLDER:
            skipped.append(str(path))
            continue
        try:
            path.write_text("", encoding="utf-8")
        except OSError:
            skipped.append(str(path))
    return skipped


def _plain(result: dict) -> str:
    lines = [result["summary"]]
    if result["flags"]:
        lines.append("To fix:")
        for f in result["flags"]:
            times = " (%d times)" % f["count"] if f["count"] > 1 else ""
            lines.append("- %s, line %d: %s%s" % (f["kind"], f["line"], f["text"], times))
    lost = [i for i in result["locked"] if not i["kept"]]
    if lost:
        lines.append("Put these back word for word:")
        for i in lost:
            lines.append("- %s: %s" % (i["kind"], i["text"]))
    elif result["locked"]:
        lines.append("Locked parts kept: %d of %d." % (len(result["locked"]), len(result["locked"])))
    if result["added"]:
        lines.append("Take these out, the original didn't say them:")
        for a in result["added"]:
            if "times" in a:
                lines.append("- %s: %s, said %d times, the original says it %d" % (
                    a["kind"], a["text"], a["times"], a["original_times"]))
            else:
                lines.append("- %s: %s" % (a["kind"], a["text"]))
    if result["changed"]:
        lines.append("Changed from the original, put it back:")
        for c in result["changed"]:
            if c["kind"] == "swapped":
                lines.append("- %s now goes with \"%s\", the original had it with \"%s\"" % (c["text"], c["now"], c["was"]))
            elif c["kind"] == "count":
                lines.append("- %s is said %d times, the original says it %d" % (c["text"], c["times"], c["original_times"]))
            elif len(c["text"].split()) > 3:
                lines.append("- a \"not\" or \"no\" from this sentence is gone: %s" % c["text"])
            else:
                lines.append("- a \"not\" or \"no\" next to %s is gone" % c["text"])
    lines.append("Length: %d words, %d characters." % (result["length"]["words"], result["length"]["chars"]))
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = _Parser(prog="ios_humanize.py", description="Check a draft for machine-sounding writing and lost locked parts.")
    sub = parser.add_subparsers(dest="command", parser_class=_Parser)
    chk = sub.add_parser("check", help="check a draft (and a rewrite against its original)")
    chk.add_argument("--text", required=True, help="the draft to check, or - for standard input")
    chk.add_argument("--original", help="the draft before the rewrite, to check the locked parts")
    chk.add_argument("--channel", choices=humanize.CHANNELS)
    chk.add_argument("--voice", help="the agent's voice file (agent/brand-voice.md)")
    chk.add_argument("--data-dir", help="the agent's data folder: its disclaimers and names on file are locked too")
    chk.add_argument("--disclaimers", help="one more file of disclaimers to lock")
    chk.add_argument("--empty-after", action="store_true",
                     help="overwrite --text and --original with nothing once read (files in a .humanize folder only)")
    chk.add_argument("--lang", choices=humanize.LANGS)
    chk.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    if args.command != "check":
        parser.error("say what to do: check")
    if args.original == "-" and args.text == "-":
        parser.error("only one of --text and --original can come from standard input")
    try:
        # Every other option first, so a typo in --voice or --data-dir stops the
        # run before --empty-after has emptied the working files.
        voice = _read(args.voice, "voice") if args.voice else None
        context = None
        if args.data_dir:
            data_dir = Path(args.data_dir).expanduser()
            if not data_dir.is_dir():
                raise UsageProblem("I couldn't find the data folder at %s." % data_dir)
            context = humanize.load_context(data_dir)
        if args.disclaimers:
            extra = humanize.parse_disclaimers(_read(args.disclaimers, "disclaimers"))
            context = context or {"disclaimers": [], "names": [], "allowed": []}
            context["disclaimers"] = list(context["disclaimers"]) + [d for d in extra if d not in context["disclaimers"]]
        for path_arg, what in ((args.text, "draft"), (args.original, "original")):
            if path_arg and path_arg != "-" and not Path(path_arg).expanduser().is_file():
                raise UsageProblem("I couldn't find the %s file at %s." % (what, Path(path_arg).expanduser()))
        try:
            text = _read(args.text, "draft")
            original = _read(args.original, "original") if args.original else None
        finally:
            skipped = _empty_working_files([args.text, args.original]) if args.empty_after else []
    except UsageProblem as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    if skipped:
        sys.stderr.write("I didn't empty %s: --empty-after only empties files in a %s folder.\n"
                         % (", ".join(skipped), WORK_FOLDER))
    if not text.strip():
        sys.stderr.write("The draft is empty, so there's nothing to check.\n")
        return 2
    if original is not None and not original.strip():
        sys.stderr.write("The original is empty, so there's nothing to compare the draft with. "
                         "Save the draft as it was before the rewrite and check again.\n")
        return 2
    result = humanize.check(text, original=original, channel=args.channel, voice_text=voice, lang=args.lang,
                            context=context)
    if args.data_dir:
        # A receipt (a hash, never the words) that these exact words went through the humanizer, so a revised
        # draft can show it really did (follow-up's draft-save asks for it).
        try:
            from insured_os import drafts as _drafts
            _drafts.record_humanized(Path(args.data_dir).expanduser(), text)
            result["receipt"] = True
        except OSError:
            result["receipt"] = False
    if args.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_plain(result) + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
