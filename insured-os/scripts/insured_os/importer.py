"""Read an agent's book in any common format and turn it into lead rows (decision D29).

Formats, all with the standard library:
  - CSV (comma, semicolon or tab; UTF-8, Windows-1252 or UTF-16, as records.read_csv reads them)
  - .xlsx (a zip of XML: the first sheet, shared strings, inline strings, date cells)
  - .vcf phone contacts (vCard 2.1, 3.0 and 4.0: FN, N, TEL, EMAIL, ADR region, folded lines,
    quoted-printable, many contacts in one file)
  - rows as JSON (what Claude read off a screenshot or a PDF), so they get the same rules

Every source becomes a Table: a header (unique column names) and rows keyed by those names,
each with the row number the agent would see. map_columns() decides what each column is,
normalize() turns rows into the import shape with warnings, and append_leads() writes
confirmed rows to leads/open-leads.csv.

Rules that never bend (docs/07-compliance.md, setup Step 7):
  - Consent is never assumed. Every consent field comes out blank (unknown).
  - date_in is blank unless a column is clearly an inquiry or form date (or the agent names one).
    The import date is never an inquiry date.
  - Dates of birth, Social Security numbers, policy numbers, bank and health columns are dropped:
    never stored, never printed.
  - Notes are scrubbed before they're kept (scrub_notes): a piece of a note that holds a health
    detail, an SSN, a policy or ID number, a date of birth or bank details is left out, and the
    warning names only the kind of detail.
  - Stops written in free text (Notes, a vCard NOTE, tags) are read with the same stop-word reader
    ios_optout.py --said uses (note_stop), so the screen can block those rows.
  - Rows are screened by their place in the table (Table.rows and Table.extra line up one to one),
    never by the row number the agent sees, and every reader gives each row its own number.
"""

import csv
import io
import json
import quopri
import re
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree

from . import identity, paths, records, voice
from .compliance import content as _content
from .compliance.rules import state_code

LEADS_FILE = "leads/open-leads.csv"
LEAD_HEADER = list(records.CSV_HEADERS[LEADS_FILE])

FORMATS = ("csv", "xlsx", "vcf", "rows-json")

# Biggest single part of an .xlsx we'll unpack (a real book is far smaller; this stops a zip bomb).
_XLSX_PART_LIMIT = 64 * 1024 * 1024
# Biggest file we'll read at all.
_FILE_LIMIT = 100 * 1024 * 1024


class ImportProblem(Exception):
    """The file can't be read as a book. The message is plain words for the agent."""


class Table:
    """header: unique column names in file order. rows: [(row number, {column: text})], each row number
    used once. extra: one dict per row, in the same order, never printed: "free_text" (text read for stops
    only, like a vCard NOTE), "warnings" (from the reader) and "given_row" (the number the rows came with,
    when they had to be numbered again). notes: plain words about the whole file. extra_columns: columns
    the file had no name for (values past the last column name). title_lines: lines skipped above the
    column names."""

    def __init__(self, header: List[str], rows: List[Tuple[int, Dict[str, str]]], fmt: str, source_file: str,
                 sheet: str = "", seen_dropped: Optional[List[object]] = None,
                 extra: Optional[List[Dict[str, object]]] = None, notes: Optional[List[str]] = None,
                 extra_columns: Optional[List[str]] = None, title_lines: int = 0):
        self.header = header
        self.rows = rows
        self.format = fmt
        self.source_file = source_file
        self.sheet = sheet
        # vCard properties dropped before they became columns: a name, or {"column", "why"}
        self.seen_dropped = list(seen_dropped or [])
        self.extra = list(extra) if extra is not None else [{} for _ in rows]
        while len(self.extra) < len(self.rows):
            self.extra.append({})
        self.notes = list(notes or [])
        self.extra_columns = list(extra_columns or [])
        self.title_lines = title_lines


def _unique_header(cells: List[str]) -> List[str]:
    out: List[str] = []
    seen: Dict[str, int] = {}
    for i, c in enumerate(cells):
        name = " ".join(str(c or "").replace("﻿", "").split()) or "Column %d" % (i + 1)
        key = name.lower()
        if key in seen:
            seen[key] += 1
            name = "%s (%d)" % (name, seen[key])
        else:
            seen[key] = 1
        out.append(name)
    return out


def _read_limited(path: Path) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ImportProblem("I couldn't open %s (%s)." % (path.name, exc.__class__.__name__))
    if size > _FILE_LIMIT:
        raise ImportProblem("%s is too big for me to read in one go (%d MB). Split it into smaller files "
                            "and import them one at a time." % (path.name, size // (1024 * 1024)))
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ImportProblem("I couldn't open %s (%s). If it's open in Excel, close it and try again."
                            % (path.name, exc.__class__.__name__))


# ---------------------------------------------------------------- CSV


def read_csv_table(path) -> Table:
    p = Path(path)
    data = _read_limited(p)
    try:
        text = records._decode(data, p)
    except records.UnreadableFileError:
        raise ImportProblem("%s was saved in a format I can't read. Open it in Google Sheets or Excel and save "
                            "it again as \"CSV UTF-8 (Comma delimited)\", then try again." % p.name)
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = text.split("\n")
    first = 0
    while first < len(lines) and records._blank(lines[first]):
        first += 1
    if first >= len(lines):
        raise ImportProblem("%s is empty." % p.name)
    # The column names may sit below a title line or two ("Contacts export 2026-11-01").
    candidates = []
    for i in range(first, len(lines)):
        if len(candidates) >= _HEADER_LOOKAHEAD:
            break
        if records._blank(lines[i]):
            continue
        delim = records._sniff_delimiter(lines[i])
        try:
            cells = next(csv.reader([lines[i]], delimiter=delim))
        except (StopIteration, csv.Error):
            cells = [lines[i]]
        candidates.append((i, cells))
    start = _pick_header(candidates)
    title_lines = sum(1 for i, _c in candidates if i < start)
    delimiter = records._sniff_delimiter(lines[start])
    body = "\n".join(lines[start:])
    reader = csv.reader(io.StringIO(body, newline=""), delimiter=delimiter)
    try:
        header_cells = next(reader)
    except (StopIteration, csv.Error):
        raise ImportProblem("I couldn't read the first line of %s as column names." % p.name)
    raw_rows: List[Tuple[int, List[str]]] = []
    try:
        line_before = reader.line_num
        for cells in reader:
            row_no = start + line_before + 1  # the line the row starts on, counting from 1
            line_before = reader.line_num
            if not cells or all(not c.strip() for c in cells):
                continue
            if [c.strip() for c in cells[:len(header_cells)]] == [c.strip() for c in header_cells]:
                continue  # a second copy of the header
            raw_rows.append((row_no, cells))
    except csv.Error as exc:
        raise ImportProblem("%s has a line I can't read (%s). Open it in Google Sheets or Excel, check the line, "
                            "and save it again as CSV." % (p.name, exc))
    width = _used_width(len(header_cells), [cells for _n, cells in raw_rows])
    header = _unique_header([c.strip() for c in header_cells] + [""] * (width - len(header_cells)))
    extra_columns = header[len(header_cells):]
    rows = [(n, {h: (cells[i] if i < len(cells) else "") for i, h in enumerate(header)}) for n, cells in raw_rows]
    notes = []
    if title_lines:
        notes.append(_title_note(title_lines, start + 1))
    if extra_columns:
        notes.append(_wide_note(extra_columns))
    return Table(header, rows, "csv", p.name, notes=notes, extra_columns=extra_columns, title_lines=title_lines)


# How many non-blank lines (or sheet rows) at the top to look through for the column names.
_HEADER_LOOKAHEAD = 10


def _header_score(cells: List[str]) -> Tuple[int, int]:
    """(cells that read as a column name this tool knows, non-empty cells)."""
    known, filled = 0, 0
    for c in cells:
        c = str(c or "").strip()
        if not c:
            continue
        filled += 1
        norm = _norm_header(c)
        if not norm:
            continue
        if (_guess_field(norm) or _guess_flag(norm) or _PRIVATE.search(norm) or _CONSENT.search(norm)
                or norm in _EXACT["date_in"]):
            known += 1
    return known, filled


def _pick_header(candidates: List[Tuple[int, List[str]]]) -> int:
    """The index of the column-name row among the first rows: the first with two or more cells that read
    as known column names; else the first with two or more cells and one known name; else the first with
    two or more cells; else the first row."""
    if not candidates:
        return 0
    scored = [(i, _header_score(cells)) for i, cells in candidates]
    for need in (2, 1):
        for i, (known, filled) in scored:
            if filled >= 2 and known >= need:
                return i
    for i, (_known, filled) in scored:
        if filled >= 2:
            return i
    return candidates[0][0]


def _used_width(header_width: int, rows: List[List[str]]) -> int:
    """The header's width, or wider when a row has a non-empty cell past the last column name."""
    width = header_width
    for cells in rows:
        for i in range(len(cells) - 1, width - 1, -1):
            if str(cells[i] or "").strip():
                width = i + 1
                break
    return width


def _title_note(count: int, header_line: int) -> str:
    return ("I skipped %d line%s above the column names (a title, not people). The column names are on "
            "line %d." % (count, "" if count == 1 else "s", header_line))


def _wide_note(columns: List[str]) -> str:
    return ("Some rows have values past the last column name, so I called %s %s. Those rows wait until the "
            "agent says what %s (--column \"%s=ignore\", or --map \"%s=dnc\" for a stop column)."
            % ("that column" if len(columns) == 1 else "those columns", ", ".join(columns),
               "it holds" if len(columns) == 1 else "they hold", columns[0], columns[0]))


# ---------------------------------------------------------------- xlsx


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _children(el, name):
    return [c for c in list(el) if _local(c.tag) == name]


def _first(el, name):
    for c in list(el):
        if _local(c.tag) == name:
            return c
    return None


def _zip_xml(zf: zipfile.ZipFile, name: str, required: bool = True):
    try:
        info = zf.getinfo(name)
    except KeyError:
        if required:
            raise ImportProblem("This spreadsheet is missing a part I need (%s). Open it in Excel or Google Sheets "
                                "and save it again as .xlsx, or save it as CSV." % name)
        return None
    if info.file_size > _XLSX_PART_LIMIT:
        raise ImportProblem("This spreadsheet is too big for me to read. Save the sheet as CSV and import that.")
    try:
        return ElementTree.fromstring(zf.read(info))
    except (ElementTree.ParseError, zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ImportProblem("Part of this spreadsheet is damaged (%s). Open it in Excel or Google Sheets and save "
                            "it again, or save it as CSV." % exc.__class__.__name__)


def _rel_target(base_dir: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    parts: List[str] = []
    for bit in (PurePosixPath(base_dir) / target).parts:
        if bit == "..":
            if parts:
                parts.pop()
        elif bit != ".":
            parts.append(bit)
    return "/".join(parts)


_BUILTIN_DATE_FORMATS = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))


def _is_date_format(code: str) -> bool:
    c = re.sub(r'"[^"]*"', "", code or "")
    c = re.sub(r"\[[^\]]*\]", "", c)
    c = re.sub(r"\\.", "", c).lower()
    if not c or c == "general":
        return False
    return "d" in c or "y" in c


def _date_styles(zf: zipfile.ZipFile) -> set:
    """Indexes of cell styles that show a date."""
    root = _zip_xml(zf, "xl/styles.xml", required=False)
    if root is None:
        return set()
    custom: Dict[int, str] = {}
    fmts = _first(root, "numFmts")
    if fmts is not None:
        for nf in _children(fmts, "numFmt"):
            try:
                custom[int(nf.get("numFmtId") or -1)] = nf.get("formatCode") or ""
            except ValueError:
                continue
    out = set()
    xfs = _first(root, "cellXfs")
    if xfs is None:
        return out
    for i, xf in enumerate(_children(xfs, "xf")):
        try:
            fid = int(xf.get("numFmtId") or 0)
        except ValueError:
            continue
        if fid in _BUILTIN_DATE_FORMATS or (fid in custom and _is_date_format(custom[fid])):
            out.add(i)
    return out


def _shared_strings(zf: zipfile.ZipFile) -> List[str]:
    root = _zip_xml(zf, "xl/sharedStrings.xml", required=False)
    if root is None:
        return []
    out = []
    for si in _children(root, "si"):
        out.append(_rich_text(si))
    return out


def _rich_text(el) -> str:
    """Every <t> under an <si> or <is>, skipping phonetic runs (<rPh>)."""
    parts: List[str] = []

    def walk(node):
        for child in list(node):
            name = _local(child.tag)
            if name == "rPh":
                continue
            if name == "t":
                parts.append(child.text or "")
            else:
                walk(child)

    walk(el)
    return "".join(parts)


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Za-z]*", ref or "").group(0).upper()
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _number_text(raw: str) -> str:
    try:
        d = Decimal(raw.strip())
    except (InvalidOperation, ValueError):
        return raw.strip()
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _serial_to_date(raw: str, date1904: bool) -> str:
    try:
        n = float(raw)
    except ValueError:
        return raw
    if n < 0 or n > 2958465:
        return raw
    base = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
    return (base + timedelta(days=int(n))).date().isoformat()


def read_xlsx_table(path) -> Table:
    p = Path(path)
    _read_limited(p)  # size check, and a plain message when it can't be opened
    try:
        zf = zipfile.ZipFile(str(p))
    except (zipfile.BadZipFile, OSError):
        raise ImportProblem("%s isn't a spreadsheet I can open. If it's an older Excel file (.xls), open it in Excel "
                            "or Google Sheets and save it as .xlsx or CSV, then try again." % p.name)
    with zf:
        wb = _zip_xml(zf, "xl/workbook.xml")
        props = _first(wb, "workbookPr")
        date1904 = props is not None and str(props.get("date1904") or "").lower() in ("1", "true")
        sheets_el = _first(wb, "sheets")
        sheets = _children(sheets_el, "sheet") if sheets_el is not None else []
        if not sheets:
            raise ImportProblem("%s has no sheets in it." % p.name)
        sheet = sheets[0]
        sheet_name = sheet.get("name") or "Sheet1"
        rid = next((v for k, v in sheet.attrib.items() if _local(k) == "id"), "")
        target = ""
        rels = _zip_xml(zf, "xl/_rels/workbook.xml.rels", required=False)
        if rels is not None and rid:
            for rel in list(rels):
                if rel.get("Id") == rid:
                    target = _rel_target("xl", rel.get("Target") or "")
                    break
        if not target:
            target = "xl/worksheets/sheet1.xml"
        shared = _shared_strings(zf)
        date_styles = _date_styles(zf)
        root = _zip_xml(zf, target)
    data = _first(root, "sheetData")
    grid: List[Tuple[int, Dict[int, str]]] = []
    renumbered = []
    if data is not None:
        last = 0
        for row_el in _children(data, "row"):
            try:
                row_no = int(row_el.get("r") or last + 1)
            except ValueError:
                row_no = last + 1
            if row_no <= last:
                # A row number used twice, or going backwards (a hand-made or damaged file): number it on
                # from the row before, so every row has its own number.
                renumbered.append(row_no)
                row_no = last + 1
            last = row_no
            cells: Dict[int, str] = {}
            next_col = 0
            for c in _children(row_el, "c"):
                ref = c.get("r") or ""
                col = _col_index(ref) if ref else next_col
                if col < 0:
                    col = next_col
                next_col = col + 1
                kind = c.get("t") or "n"
                v = _first(c, "v")
                raw = v.text if v is not None and v.text is not None else ""
                if kind == "s":
                    try:
                        text = shared[int(raw)]
                    except (ValueError, IndexError):
                        text = ""
                elif kind == "inlineStr":
                    is_el = _first(c, "is")
                    text = _rich_text(is_el) if is_el is not None else ""
                elif kind in ("str", "d"):
                    text = raw
                elif kind == "b":
                    text = "TRUE" if raw.strip() == "1" else "FALSE"
                elif kind == "e":
                    text = ""
                else:
                    try:
                        style = int(c.get("s") or 0)
                    except ValueError:
                        style = 0
                    if raw and style in date_styles:
                        text = _serial_to_date(raw, date1904)
                    else:
                        text = _number_text(raw) if raw else ""
                cells[col] = text
            grid.append((row_no, cells))
    filled = [(i, cells) for i, (_n, cells) in enumerate(grid) if any(str(v).strip() for v in cells.values())]
    if not filled:
        raise ImportProblem("The first sheet of %s (%s) is empty." % (p.name, sheet_name))
    candidates = []
    for i, cells in filled[:_HEADER_LOOKAHEAD]:
        width = max(cells) + 1 if cells else 0
        candidates.append((i, [cells.get(k, "") for k in range(width)]))
    header_at = _pick_header(candidates)
    title_lines = sum(1 for i, _c in candidates if i < header_at)
    head_cells = grid[header_at][1]
    head_width = max(head_cells) + 1 if head_cells else 0
    body = [(n, cells) for n, cells in grid[header_at + 1:] if any(str(v).strip() for v in cells.values())]
    width = _used_width(head_width, [[cells.get(k, "") for k in range(max(cells) + 1)] for _n, cells in body])
    header = _unique_header([head_cells.get(i, "") for i in range(head_width)] + [""] * (width - head_width))
    extra_columns = header[head_width:]
    rows: List[Tuple[int, Dict[str, str]]] = []
    for row_no, cells in body:
        rows.append((row_no, {h: cells.get(i, "") for i, h in enumerate(header)}))
    notes = []
    if renumbered:
        notes.append("Some rows in this sheet repeated a row number (%s), so I numbered them on from the row "
                     "before. Use the row numbers in this list." % ", ".join(str(n) for n in sorted(set(renumbered))))
    if title_lines:
        notes.append(_title_note(title_lines, grid[header_at][0]))
    if extra_columns:
        notes.append(_wide_note(extra_columns))
    return Table(header, rows, "xlsx", p.name, sheet=sheet_name, notes=notes, extra_columns=extra_columns,
                 title_lines=title_lines)


# ---------------------------------------------------------------- vCard


_VCARD_MOBILE = {"cell", "mobile", "iphone", "text", "cellular"}


def _vcard_lines(text: str) -> List[str]:
    """Unfold: a line that starts with a space or a tab carries on the line before (RFC 6350, 2425).
    vCard 2.1 quoted-printable values that end in "=" carry on the next line too."""
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []
    for line in raw:
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
            continue
        if out and _is_qp(out[-1]) and out[-1].endswith("="):
            out[-1] = out[-1][:-1] + line
            continue
        out.append(line)
    return out


def _is_qp(line: str) -> bool:
    head = line.split(":", 1)[0].upper()
    return "QUOTED-PRINTABLE" in head


def _split_unescaped(value: str, sep: str) -> List[str]:
    parts, buf, esc = [], [], False
    for ch in value:
        if esc:
            buf.append("\\" + ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == sep:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if esc:
        buf.append("\\")
    parts.append("".join(buf))
    return parts


def _vunescape(value: str) -> str:
    out, esc = [], False
    for ch in value:
        if esc:
            out.append({"n": " ", "N": " ", ",": ",", ";": ";", "\\": "\\", ":": ":"}.get(ch, ch))
            esc = False
        elif ch == "\\":
            esc = True
        else:
            out.append(ch)
    return " ".join("".join(out).split())


def _parse_vcard_line(line: str):
    """(NAME, {PARAM: [values]}, value) for one unfolded line, or None."""
    # The name part ends at the first ":" that isn't inside a quoted parameter value.
    quote = False
    cut = -1
    for i, ch in enumerate(line):
        if ch == '"':
            quote = not quote
        elif ch == ":" and not quote:
            cut = i
            break
    if cut <= 0:
        return None
    head, value = line[:cut], line[cut + 1:]
    bits = head.split(";")
    name = bits[0].strip()
    if "." in name:
        name = name.rsplit(".", 1)[1]  # item1.TEL -> TEL
    params: Dict[str, List[str]] = {}
    for bit in bits[1:]:
        bit = bit.strip()
        if not bit:
            continue
        if "=" in bit:
            k, v = bit.split("=", 1)
            vals = [x.strip().strip('"') for x in v.split(",") if x.strip()]
        else:
            k, vals = "TYPE", [bit]  # vCard 2.1: TEL;CELL;VOICE
        params.setdefault(k.strip().upper(), []).extend(x.lower() for x in vals)
    if "QUOTED-PRINTABLE" in [x.upper() for x in params.get("ENCODING", [])]:
        charset = (params.get("CHARSET") or ["utf-8"])[0]
        try:
            value = quopri.decodestring(value.encode("latin-1", "replace")).decode(charset, "replace")
        except LookupError:
            value = quopri.decodestring(value.encode("latin-1", "replace")).decode("utf-8", "replace")
    return name.upper(), params, value


def read_vcf_table(path) -> Table:
    p = Path(path)
    data = _read_limited(p)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", "replace")
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252", "replace")
    text = text.lstrip("﻿")
    cards: List[Dict[str, object]] = []
    current: Optional[Dict[str, object]] = None
    depth = 0
    dropped: List[str] = []
    for line in _vcard_lines(text):
        if not line.strip():
            continue
        parsed = _parse_vcard_line(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if name == "BEGIN" and value.strip().upper() == "VCARD":
            depth += 1
            if depth == 1:
                current = {"fn": "", "n": None, "tels": [], "emails": [], "adrs": [], "org": "", "notes": [],
                           "cut_off": False}
            continue
        if name == "END" and value.strip().upper() == "VCARD":
            depth -= 1
            if depth == 0 and current is not None:
                cards.append(current)
                current = None
            depth = max(depth, 0)
            continue
        if current is None or depth != 1:
            continue
        types = set(params.get("TYPE", []))
        if name == "FN":
            current["fn"] = _vunescape(value)
        elif name == "N":
            current["n"] = [_vunescape(x) for x in _split_unescaped(value, ";")]
        elif name == "TEL":
            v = value.strip()
            if v.lower().startswith("tel:"):
                v = v[4:]
            current["tels"].append((v, bool(types & _VCARD_MOBILE), "pref" in types or "PREF" in params))
        elif name == "EMAIL":
            current["emails"].append(_vunescape(value))
        elif name == "ADR":
            parts = [_vunescape(x) for x in _split_unescaped(value, ";")]
            current["adrs"].append((parts, "home" in types))
        elif name == "ORG":
            current["org"] = " ".join(x for x in (_vunescape(y) for y in _split_unescaped(value, ";")) if x)
        elif name == "NOTE":
            # Never kept or printed (a note can hold health details). Only read for a stop ("do not call").
            current["notes"].append(_vunescape(value))
            if not any(isinstance(d, dict) and d.get("column") == "NOTE" for d in dropped):
                dropped.append({"column": "NOTE", "why": VCARD_NOTE_WHY})
        elif name in ("BDAY", "ANNIVERSARY"):
            if name not in dropped:
                dropped.append(name)
    if current is not None:
        # The file ended before this contact's END:VCARD (a cut-off export). Keep what's there and say so.
        current["cut_off"] = True
        cards.append(current)
    if not cards:
        raise ImportProblem("I couldn't find any contacts in %s. A phone contacts export starts with "
                            "BEGIN:VCARD. Export the contacts again and try once more." % p.name)
    rows: List[Tuple[int, Dict[str, str]]] = []
    extra: List[Dict[str, object]] = []
    columns: List[str] = []
    notes: List[str] = []

    def put(row, col, value):
        if col not in columns:
            columns.append(col)
        row[col] = value

    for i, card in enumerate(cards, start=1):
        row: Dict[str, str] = {}
        n = card["n"] or []
        first = " ".join(x for x in (n[1] if len(n) > 1 else "", n[2] if len(n) > 2 else "") if x).strip()
        last = " ".join(x for x in (n[0] if n else "", n[4] if len(n) > 4 else "") if x).strip()
        if first or last:
            put(row, "First Name", first)
            put(row, "Last Name", last)
        elif card["fn"]:
            put(row, "Name", card["fn"])
        if card["org"]:
            put(row, "Company", card["org"])
        tels = sorted(card["tels"], key=lambda t: (not t[1], not t[2]))  # mobile first, then preferred
        for k, (num, _mobile, _pref) in enumerate(tels):
            put(row, "Phone" if k == 0 else "Phone (%d)" % (k + 1), num)
        for k, mail in enumerate(card["emails"]):
            put(row, "Email" if k == 0 else "Email (%d)" % (k + 1), mail)
        region = ""
        for parts, _home in sorted(card["adrs"], key=lambda a: not a[1]):
            country = parts[6].strip().lower() if len(parts) > 6 else ""
            if country and country not in ("us", "usa", "u.s.", "u.s.a.", "united states",
                                           "united states of america"):
                continue
            if len(parts) > 4 and parts[4].strip():
                region = parts[4].strip()
                break
        if region:
            put(row, "State", region)
        rows.append((i, row))
        info: Dict[str, object] = {}
        if card["notes"]:
            info["free_text"] = [x for x in card["notes"] if x]
        if card["cut_off"]:
            info["warnings"] = [_warn("cut_off", "This contact was cut off at the end of the file (it has no "
                                                 "END:VCARD line), so some of its details may be missing. Check "
                                                 "it with the agent, or export the contacts again.")]
            notes.append("The last contact in the file was cut off (row %d): the file ends before that contact "
                         "does. I kept what's there and marked it." % i)
        extra.append(info)
    header = columns
    rows = [(n, {h: r.get(h, "") for h in header}) for n, r in rows]
    return Table(header, rows, "vcf", p.name, seen_dropped=dropped, extra=extra, notes=notes)


# ---------------------------------------------------------------- rows from Claude (screenshots, PDFs)


def read_rows_json(text: str, label: str = "rows-json") -> Table:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ImportProblem("The rows aren't valid JSON (%s). Give a list of objects, one per person." % exc)
    source = label
    if isinstance(data, dict):
        source = str(data.get("source_file") or label)
        data = data.get("rows")
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise ImportProblem("The rows need to be a list of objects, one per person, like "
                            "[{\"first_name\": \"Ana\", \"last_name\": \"Rivera\", \"phone\": \"215-555-0101\"}].")
    columns: List[str] = []
    rows: List[Tuple[int, Dict[str, str]]] = []
    given: List[object] = []
    for i, obj in enumerate(data, start=1):
        row: Dict[str, str] = {}
        for k, v in obj.items():
            if k in ("row", "source_file"):
                continue
            if isinstance(v, (list, tuple)):
                v = " / ".join(str(x) for x in v if x is not None and str(x).strip())
            elif v is None:
                v = ""
            elif isinstance(v, bool):
                v = "TRUE" if v else "FALSE"
            name = " ".join(str(k).split())
            if name not in columns:
                columns.append(name)
            row[name] = str(v)
        n = obj.get("row")
        given.append(n)
        rows.append((n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else i, row))
        if obj.get("source_file"):
            source = str(obj.get("source_file"))
    extra: List[Dict[str, object]] = [{} for _ in rows]
    notes: List[str] = []
    numbers = [n for n, _r in rows]
    if len(set(numbers)) != len(numbers):
        # Page-by-page numbers repeat (page 1 row 1, page 2 row 1). Number the rows straight through in the
        # order given, so each row has its own number, and keep the number it came with.
        repeats = sorted({n for n in numbers if numbers.count(n) > 1})
        notes.append("Some rows shared a row number (%s), so I numbered the rows 1 to %d in the order given. "
                     "Use these numbers with --only-rows and --skip-rows; each row's given_row is the number it "
                     "came with." % (", ".join(str(n) for n in repeats), len(rows)))
        for i, g in enumerate(given):
            if g is not None and str(g).strip():
                extra[i]["given_row"] = g
        rows = [(i, r) for i, (_n, r) in enumerate(rows, start=1)]
    return Table(columns, [(n, {h: r.get(h, "") for h in columns}) for n, r in rows], "rows-json", source,
                 extra=extra, notes=notes)


def read_table(path) -> Table:
    """Read a CSV, .xlsx or .vcf file by its extension (and its first bytes when the extension is unusual)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise ImportProblem("There's no file at %s." % p)
    ext = p.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx_table(p)
    if ext in (".vcf", ".vcard"):
        return read_vcf_table(p)
    if ext == ".xls":
        raise ImportProblem("%s is an older Excel file (.xls). Open it in Excel or Google Sheets and save it as .xlsx "
                            "or CSV, then try again." % p.name)
    if ext in (".png", ".jpg", ".jpeg", ".heic", ".gif", ".webp", ".pdf"):
        raise ImportProblem("%s is a picture or a PDF. Read it yourself, show the agent the rows, and pass them in "
                            "with --rows-json so they get the same checks." % p.name)
    try:
        with open(p, "rb") as fh:
            head = fh.read(512)
    except OSError as exc:
        raise ImportProblem("I couldn't open %s (%s)." % (p.name, exc.__class__.__name__))
    if head.startswith(b"PK\x03\x04"):
        return read_xlsx_table(p)
    if b"BEGIN:VCARD" in head.upper():
        return read_vcf_table(p)
    return read_csv_table(p)


# ---------------------------------------------------------------- what each column is


def _norm_header(name: str) -> str:
    h = re.sub(r"\(\d+\)$", "", str(name or "")).strip().lower()
    h = h.replace("#", " number ").replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", h).split())


FIELDS = ("first_name", "last_name", "name", "mobile", "phone", "email", "state", "notes", "product_interest",
          "source", "date_in", "company", "ignore")

_EXACT = {
    "first_name": {"first name", "first", "firstname", "given name", "fname", "first nm", "nombre", "primer nombre"},
    "last_name": {"last name", "last", "lastname", "surname", "family name", "lname", "last nm", "apellido",
                  "apellidos"},
    "name": {"name", "full name", "fullname", "contact name", "contact", "client name", "lead name", "customer name",
             "client", "customer", "prospect", "prospect name", "display name", "nombre completo"},
    "mobile": {"mobile", "mobile phone", "cell", "cell phone", "cellphone", "mobile number", "cell number",
               "mobile phone number", "cell phone number", "celular", "movil", "sms number", "text number"},
    "phone": {"phone", "phone number", "phone 1", "phone1", "primary phone", "home phone", "work phone",
              "telephone", "tel", "phone 2", "phone2", "other phone", "business phone", "landline", "main phone",
              "telefono", "contact phone", "best phone", "alt phone", "alternate phone"},
    "email": {"email", "e mail", "email address", "e mail address", "email 1", "primary email", "personal email",
              "work email", "email 2", "other email", "correo", "correo electronico"},
    "state": {"state", "st", "state province", "province", "region", "mailing state", "home state", "address state",
              "state code", "estado", "state abbreviation"},
    "notes": {"notes", "note", "comments", "comment", "remarks"},
    "product_interest": {"product", "product interest", "products", "interest", "interested in", "coverage type",
                         "insurance type", "policy type", "product type", "line of business", "coverage interest"},
    "source": {"source", "lead source", "lead type", "campaign", "vendor", "lead vendor", "referral source"},
    "company": {"company", "company name", "organization", "organisation", "org", "business", "business name",
                "employer"},
    # A date that plainly says when the person asked about coverage or filled in a form.
    "date_in": {"date in", "inquiry date", "inquiry", "inquired", "inquired on", "date of inquiry", "form date",
                "form submitted", "form submitted date", "form submission date", "form fill date", "submitted",
                "submitted on", "submitted at", "submission date", "date submitted", "request date",
                "quote request date", "quote requested", "quote requested on", "requested on", "lead date",
                "fecha de solicitud"},
}

# Dates that look handy and are NOT inquiry dates: when a row was made or changed in some tool.
_NOT_INQUIRY = re.compile(r"\b(created|added|imported|import|modified|updated|last|edited|uploaded|synced|"
                          r"exported|birth|dob|anniversary|renewal|issue|effective|due|appointment|next|follow)\b")
_DATEISH = re.compile(r"\b(date|dated|time|timestamp|on|at|when)\b")

# Columns that are never stored or printed (private, docs/06-data-model.md).
_PRIVATE = re.compile(
    r"\b(dob|d o b|birth|birthday|birthdate|bday|age|ssn|ss number|social|social security|sin|tin|tax id|"
    r"policy number|policy no|policy num|policy id|contract number|certificate number|bank|routing|aba|"
    r"account number|account no|acct|iban|card number|credit card|cvv|driver|drivers license|dl number|"
    r"license number|passport|id number|state id|health|medical|medication|medications|meds|rx|prescription|"
    r"condition|conditions|diagnosis|diagnoses|illness|height|weight|bmi|tobacco|smoker|nicotine|"
    r"beneficiary ssn|mbi|medicare number|medicaid)\b")

# Columns the opt-out screen reads (ios_optout field names). Anything that means "don't contact".
# sms_opt_out is a stop on texts only (an "SMS Opt Out" or "Do Not Text" column): the screen reads it the way
# ios_optout.py reads opted_out with --channel sms, so calls and email aren't touched (round 9 scope).
SMS_ONLY = "sms_opt_out"
_FLAG_EXACT = {
    SMS_ONLY: {"sms opt out", "sms opted out", "sms optout", "sms optedout", "text opt out", "text opted out",
               "text optout", "texts opt out", "texting opt out", "do not text", "dont text", "don t text",
               "do not sms", "no texts", "no text", "no sms", "sms stop", "text stop", "stop texts", "stop sms",
               "sms unsubscribed", "sms unsubscribe", "text unsubscribed", "opted out of texts",
               "opted out of sms", "opted out of texting", "sms dnd", "text dnd", "sms blocked", "texts blocked"},
    "dnd": {"dnd", "do not disturb", "dnd status", "dnd all", "dnd flag"},
    "opted_out": {"opted out", "opt out", "optout", "opted out status", "do not contact", "dnc all", "remove",
                  "removed", "stop", "stopped", "suppressed", "suppression", "blocked", "opt out all",
                  "do not contact flag", "no contact"},
    "unsubscribed": {"unsubscribed", "unsubscribe", "email unsubscribed", "email unsubscribe", "do not email",
                     "email opt out", "email opted out", "email optout", "unsubscribed from email",
                     "email suppressed", "no email"},
    "dnc": {"dnc", "do not call", "dnc status", "dnc flag", "national dnc", "dnc list", "dnc registry",
            "dnc scrub", "dnc result", "on dnc", "do not call list", "do not call status", "no call"},
    "status": {"status", "lead status", "contact status", "client status", "stage", "disposition"},
}

_CONSENT = re.compile(r"\b(consent\w*|opt ?in|opted ?in|tcpa|(?:sms|text|texting|texts|call|calling|calls|email|"
                      r"whatsapp) (?:ok|okay|allowed|permission)|ok to (?:text|call|email|contact)|can (?:text|call)|"
                      r"permission|agreed|express written)\b")


def _guess_field(norm: str) -> str:
    for field in ("first_name", "last_name", "name", "mobile", "phone", "email", "state", "notes",
                  "product_interest", "source", "company", "date_in"):
        if norm in _EXACT[field]:
            return field
    words = set(norm.split())
    if words & {"consent", "opt", "opted", "unsub", "unsubscribed", "dnc", "dnd", "status", "type", "label",
                "verified", "valid", "bounced", "bounce", "ok", "carrier", "count"}:
        return ""
    if words & {"mobile", "cell", "cellphone"}:
        return "mobile"
    if words & {"phone", "telephone", "tel"}:
        return "phone"
    if words & {"email", "emails"} or "e mail" in norm:
        return "email"
    return ""


_TEXT_WORD = re.compile(r"\b(?:sms|text|texts|texting|txt)\b")
_STOP_WORD = re.compile(r"\b(?:opt(?:ed)? ?out|optout|stop|stopped|unsub\w*|do not|dont|don t|no|dnd|block\w*)\b")


def _guess_flag(norm: str) -> str:
    for field, names in _FLAG_EXACT.items():
        if norm in names:
            return field
    if _TEXT_WORD.search(norm) and _STOP_WORD.search(norm) and not _CONSENT.search(norm) \
            and not re.search(r"\b(?:call|calls|calling|phone|email|contact|all)\b", norm):
        return SMS_ONLY  # a stop that names texts and nothing else
    if re.search(r"\b(do not|dont|don t) (contact|text|message|sms)\b", norm):
        return "opted_out"
    if re.search(r"\bdo not call\b|\bdnc\b", norm):
        return "dnc"
    if re.search(r"\bunsub", norm) or re.search(r"\bdo not (email|mail)\b", norm):
        return "unsubscribed"
    if re.search(r"\bdnd\b|\bdo not disturb\b", norm):
        return "dnd"
    if re.search(r"\bopt(ed)? ?out\b", norm):
        return "opted_out"
    return ""


class Mapping:
    """What each column of a table is.

    fields: {field: [columns]} for the import (first_name, last_name, name, mobile, phone, email,
            state, notes, product_interest, source, date_in, company)
    flags:  {column: ios_optout field} for the opt-out screen (dnd, opted_out, unsubscribed, dnc, status)
    flag_values: {column: [extra values that mean stop]} given by the agent
    dropped: [{"column", "why"}] never read
    ignored: columns nobody uses
    consent_columns: columns that talk about consent (never read as consent)
    dates_not_used: date columns that aren't inquiry dates
    """

    def __init__(self):
        self.fields: Dict[str, List[str]] = {}
        self.flags: Dict[str, str] = {}
        self.flag_values: Dict[str, List[str]] = {}
        self.dropped: List[Dict[str, str]] = []
        self.ignored: List[str] = []
        self.consent_columns: List[str] = []
        self.dates_not_used: List[str] = []
        self.by_column: Dict[str, str] = {}
        self.agent_named: set = set()  # columns the agent said what they are (--column or --map)
        self.free_text: List[str] = []  # columns read for stops written in words, never written

    def text_columns(self) -> List[str]:
        """Every column read for a stop written in words: the notes columns and the free-text columns."""
        out: List[str] = []
        for col in list(self.fields.get("notes") or []) + self.free_text:
            if col not in out:
                out.append(col)
        return out

    def first(self, field: str) -> str:
        cols = self.fields.get(field) or []
        return cols[0] if cols else ""

    def to_dict(self) -> Dict[str, object]:
        return {"used": dict(self.by_column), "stop_columns": dict(self.flags),
                "dropped": [dict(d) for d in self.dropped], "ignored": list(self.ignored),
                "consent_columns": list(self.consent_columns), "date_in_column": self.first("date_in"),
                "dates_not_used": list(self.dates_not_used), "read_for_stops": self.text_columns()}


PRIVATE_WHY = "private (a date of birth, an ID or account number, a policy number or a health detail): never stored"
VCARD_NOTE_WHY = ("phone contact notes: read only for a stop (\"do not call\"), never stored or shown, because "
                  "they can hold health details")
STOP_FIELDS = ("opted_out", "dnd", "unsubscribed", "dnc", "status", SMS_ONLY)

# Columns nobody maps that can still hold a stop written in words ("Tags: DNC", "Lead Notes: do not call").
# The screen reads them, and the notes columns, for stops; they're never written anywhere.
_FREE_TEXT = re.compile(r"\b(?:notes?|comments?|remarks?|memo|memos|tags?|labels?|description|details|outcome|"
                        r"result|reason|history|activity|flags?|groups?|lists?|disposition)\b")


def map_columns(header: List[str], overrides: Optional[Dict[str, str]] = None,
                flag_overrides: Optional[Dict[str, Tuple[str, List[str]]]] = None,
                seen_dropped: Optional[List[object]] = None, extra_columns: Optional[List[str]] = None) -> Mapping:
    """Decide what each column holds. overrides: {column: field or "ignore"} from the agent
    (--column). flag_overrides: {column: (ios_optout field, sms_opt_out or "ignore", [extra stop values])}
    (--map). extra_columns: columns the file had no name for (read for stops until the agent names them)."""
    m = Mapping()
    overrides = {k.lower(): v for k, v in (overrides or {}).items()}
    flag_overrides = {k.lower(): v for k, v in (flag_overrides or {}).items()}
    for col in header:
        norm = _norm_header(col)
        low = col.lower()
        if low in flag_overrides:
            m.agent_named.add(col)
            field, values = flag_overrides[low]
            if field != "ignore":
                m.flags[col] = field
                if values:
                    m.flag_values[col] = list(values)
                m.by_column[col] = "stop:" + field
            else:
                m.ignored.append(col)
            continue
        if low in overrides:
            m.agent_named.add(col)
            field = overrides[low]
            if field == "ignore":
                m.ignored.append(col)
            else:
                m.fields.setdefault(field, []).append(col)
                m.by_column[col] = field
            continue
        if _PRIVATE.search(norm):
            m.dropped.append({"column": col, "why": PRIVATE_WHY})
            continue
        flag = _guess_flag(norm)
        if flag:
            m.flags[col] = flag
            m.by_column[col] = "stop:" + flag
            continue
        if _CONSENT.search(norm):
            m.consent_columns.append(col)
            continue
        field = _guess_field(norm)
        if field:
            m.fields.setdefault(field, []).append(col)
            m.by_column[col] = field
            continue
        if (_FREE_TEXT.search(norm) and not _DATEISH.search(norm)) or col in (extra_columns or ()):
            m.ignored.append(col)
            m.free_text.append(col)
            continue
        if _DATEISH.search(norm) or _NOT_INQUIRY.search(norm):
            m.dates_not_used.append(col)
            continue
        m.ignored.append(col)
    for name in seen_dropped or []:
        if isinstance(name, dict):
            m.dropped.append(dict(name))
        else:
            m.dropped.append({"column": name, "why": PRIVATE_WHY})
    return m


# ---------------------------------------------------------------- values


def format_phone(key: str) -> str:
    return "%s-%s-%s" % (key[:3], key[3:6], key[6:]) if len(key) == 10 else key


def phones_from(values: List[str]) -> Tuple[List[str], List[str]]:
    """(10-digit phone keys in order, cells that held no readable US number)."""
    out: List[str] = []
    bad: List[str] = []
    for v in values:
        v = str(v or "").strip()
        if not v:
            continue
        keys = []
        for piece in re.split(r"\s*(?:/|\||\bor\b|\band\b|&|\n)\s*", v):
            d = records.digits(identity.clean_phone_text(piece))
            if not d:
                continue
            if len(d) == 10 or (len(d) == 11 and d.startswith("1")):
                keys.append(d[-10:])
            else:
                bad.append(piece.strip())
        for k in keys:
            if k not in out:
                out.append(k)
    return out, bad


def emails_from(values: List[str]) -> Tuple[List[str], List[str]]:
    out: List[str] = []
    bad: List[str] = []
    for v in values:
        v = str(v or "").strip()
        if not v:
            continue
        keys = identity.email_keys(v)
        if not keys:
            bad.append(v)
        for k in keys:
            if k not in out:
                out.append(k)
    return out, bad


_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v"}


def split_name(full: str) -> Tuple[str, str]:
    """("First", "Last") from "First Last", "Last, First" or "First Middle Last Jr"."""
    full = " ".join(str(full or "").split())
    if not full:
        return "", ""
    if "," in full:
        last, first = [x.strip() for x in full.split(",", 1)]
        if first.lower().rstrip(".") not in {x.rstrip(".") for x in _SUFFIXES}:
            return first, last
    bits = full.split(" ")
    if len(bits) == 1:
        return bits[0], ""
    suffix = ""
    if bits[-1].lower() in _SUFFIXES and len(bits) > 2:
        suffix = " " + bits.pop()
    return " ".join(bits[:-1]), bits[-1] + suffix


_BUSINESS = re.compile(
    r"\b(llc|l\.l\.c|inc|incorporated|corp|corporation|company|ltd|llp|pllc|group|agency|insurance|services|"
    r"solutions|enterprises|holdings|associates|partners|bank|church|ministries|school|academy|university|"
    r"college|clinic|hospital|pharmacy|restaurant|cafe|salon|motors|realty|properties|construction|plumbing|"
    r"electric|dental|foundation|department|dept|hoa|cooperative|co-op|store|shop|market|studio|logistics|"
    r"consulting|trucking|landscaping|roofing|cleaning|daycare)\b\.?", re.I)


def looks_like_business(name: str) -> bool:
    return bool(_BUSINESS.search(str(name or "")))


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}


def parse_date(value: str) -> Optional[date]:
    """A date from 2026-11-03, 2026-11-03T14:20, 11/3/2026, 11/3/26, Nov 3, 2026 or 3 Nov 2026. None if unreadable."""
    s = str(value or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ].*)?$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2}|\d{4})(?:\s.*)?$", s)
    if m:
        y = int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, int(m.group(1)), int(m.group(2)))  # US order: month first
        except ValueError:
            return None
    m = re.match(r"^([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", s)
    if m and m.group(1).lower() in _MONTHS:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})", s)
    if m and m.group(2).lower() in _MONTHS:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
        except ValueError:
            return None
    if re.match(r"^\d{5}(\.\d+)?$", s):  # a spreadsheet date number that came through as text
        try:
            return date(1899, 12, 30) + timedelta(days=int(float(s)))
        except (ValueError, OverflowError):
            return None
    return None


# ---------------------------------------------------------------- people already on file


class OnFile:
    """Who's already in the data folder, for the duplicate warning."""

    def __init__(self, data_dir=None):
        self.by_phone: Dict[str, object] = {}
        self.by_email: Dict[str, object] = {}
        self.by_name: Dict[str, List[object]] = {}
        self.ids: set = set()
        self.problem = ""
        if data_dir is None:
            return
        try:
            everyone = identity.people(data_dir)
        except records.UnreadableFileError as exc:
            self.problem = "%s %s" % (exc.reason, exc.fix)
            return
        for p in everyone:
            for k in p.phones:
                self.by_phone.setdefault(k, p)
            for k in p.emails:
                self.by_email.setdefault(k, p)
            key = identity.name_key(p.name)
            if key:
                self.by_name.setdefault(key, []).append(p)
            self.ids.update(i for i in p.ids if i)


def _and(items: List[str]) -> str:
    items = [str(i) for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _warn(code: str, message: str, **extra) -> Dict[str, object]:
    out: Dict[str, object] = {"code": code, "message": message}
    out.update(extra)
    return out


def _cell(row: Dict[str, str], cols: List[str]) -> List[str]:
    return [str(row.get(c) or "").strip() for c in cols if str(row.get(c) or "").strip()]


def _one(row: Dict[str, str], cols: List[str]) -> str:
    """The first column of these that has a value (a single-value field)."""
    vals = _cell(row, cols)
    return " ".join(vals[0].split()) if vals else ""


# ---------------------------------------------------------------- notes: private details out, stops found

# A note is cut into pieces at " - ", ";", a new line, ", " or the end of a sentence; a piece that holds a
# private detail is left out whole, so nothing of it is kept ("diabetic on insulin A1C 9" goes, not just
# "diabetic").
_NOTE_SPLIT = re.compile(r"(\s+[-\u2013\u2014|/~]+\s+|\s*[;\n]+\s*|(?<=[.!?])\s+|,\s+)")
_DOB_LABEL = re.compile(r"(?i)\b(?:dob|d\.o\.b\.?|date\s+of\s+birth|birth\s*date|fecha\s+de\s+nacimiento)\b")
_BIRTH_WORD = re.compile(r"(?i)\b(?:born|birthday|bday|b-day|cumplea\w+|naci[oó]|nacid[oa])\b")
_MONTH_WORD = re.compile(r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b")
_BANK_WORD = re.compile(r"(?i)\b(?:bank|banking|routing|aba|account|acct|iban|checking|savings|ach|eft|"
                        r"direct\s+debit|cuenta|banco)\b")
_SSN_WORD = re.compile(r"(?i)\b(?:ssn|ss#|social\s+security|seguro\s+social)\b")
_ID_LABEL_VALUE = [(kind, re.compile(label + _content._ID_VALUE.pattern, re.I)) for kind, label in _content._ID_LABELS]
_KIND_ORDER = ("a health detail", "a Social Security number", "a date of birth", "a policy or ID number",
               "bank or card details")


def _note_kinds(piece: str) -> List[str]:
    """The kinds of private detail in one piece of a note (plain words, never the detail)."""
    kinds: List[str] = []

    def add(kind):
        if kind not in kinds:
            kinds.append(kind)

    if _content._HEALTH_RE.search(piece) or voice._HEALTH.search(voice.fold(piece)) or voice._HEIGHT.search(piece):
        add("a health detail")
    if (voice._SSN.search(piece) or voice._SSN_LABELED.search(piece) or voice._SSN_LAST4.search(piece)
            or _content._SSN.search(piece) or _content._NINE.search(piece)
            or (_SSN_WORD.search(piece) and re.search(r"\d{4}", piece))):
        add("a Social Security number")
    has_digit = bool(re.search(r"\d", piece))
    if _DOB_LABEL.search(piece) or (_BIRTH_WORD.search(piece) and (has_digit or _MONTH_WORD.search(piece))):
        add("a date of birth")
    for kind, pat in _ID_LABEL_VALUE:
        for m in pat.finditer(piece):
            if len(re.sub(r"\D", "", m.group("val"))) >= 5:
                add({"an SSN": "a Social Security number", "a bank number": "bank or card details",
                     "a card number": "bank or card details"}.get(kind, "a policy or ID number"))
    bare = _content._BARE_POLICY.search(piece)
    if bare and len(re.sub(r"\D", "", bare.group("val"))) >= 6:
        add("a policy or ID number")
    if (voice._LABELED_NUMBER.search(piece) or voice._MBI.search(piece) or _content._MBI.search(piece)
            or voice._CODE_ANY_CASE.search(piece) or _content._ALNUM_POLICY.search(piece)
            or _content._LONG.search(piece)):
        add("a policy or ID number")
    card = _content._CARD.search(piece)
    if card and 13 <= len(re.sub(r"\D", "", card.group(0))) <= 19:
        add("bank or card details")
    if _BANK_WORD.search(piece) and re.search(r"\d{4}", piece):
        add("bank or card details")
    return kinds


def scrub_notes(text: str) -> Tuple[str, List[str]]:
    """(the note with every piece that holds a private detail left out, the kinds left out). A health
    detail, an SSN, a policy or ID number, a date of birth or bank details never goes into a lead's notes
    (docs/07-compliance.md; the lead file feeds the CRM's views). The kinds are plain words, never the
    detail itself."""
    text = " ".join(str(text or "").split())
    if not text:
        return "", []
    parts = _NOTE_SPLIT.split(text)
    kept: List[Tuple[str, str]] = []  # (the separator before it, the piece)
    found: List[str] = []
    for i in range(0, len(parts), 2):
        piece = parts[i]
        if not piece.strip():
            continue
        kinds = _note_kinds(piece)
        if kinds:
            for k in kinds:
                if k not in found:
                    found.append(k)
            continue
        kept.append((parts[i - 1] if i > 0 else "", piece))
    if not found:
        return text, []
    out = "".join((sep if j else "") + piece for j, (sep, piece) in enumerate(kept)).strip(" ,;-|/~")
    found.sort(key=lambda k: _KIND_ORDER.index(k) if k in _KIND_ORDER else len(_KIND_ORDER))
    return out, found


_NOTE_STOPISH = re.compile(
    r"\b(?:dnc|dnd|do not (?:contact|call|text|message|email|disturb)|(?:don'?t|dont) (?:contact|call|text|message|"
    r"email)|opt(?:ed)?[ -]?out\w*|optout|unsub\w*|remove(?:d)? (?:me|him|her|them|from)|take (?:me|him|her|them) "
    r"off|no (?:more )?(?:calls|texts|contact|emails|messages)|revoked?|cease|harass\w*|suppress\w*|"
    r"stop (?:calling|texting|contacting|emailing|messaging)|wrong number|blocked|leave (?:me|him|her|them) alone|"
    r"no (?:llamar|contactar|me llame|la llame|lo llame))\b", re.I)
_CHANNEL_STOP = re.compile(
    r"\b(?:stop|quit|no more|don't|dont|do not|never|not to|no)\s+(?:to\s+)?(?P<what>text|texts|texting|txt|sms|"
    r"call|calls|calling|phone|email|emails|emailing|e mail|whatsapp|message|messages|messaging)\b")
_GENERIC_STOP = re.compile(r"\b(?:contact\w*|dnd|disturb|opt\w* ?out|optout|remove\w*|alone|list|stop\w*|quit|"
                           r"cancel\w*|revoke\w*|harass\w*|cease|suppress\w*|block\w*|wrong number|unsub\w*|"
                           r"anything|anyone|anymore|all)\b")


def note_channels(text: str) -> List[str]:
    """What a stop written in words covers, on the strict side: "do not text" is texts, "do not call" (or DNC)
    is calls and texts, "do not email" is email, and anything wider or unclear ("do not contact", "STOP",
    "DND") is every channel."""
    t = " ".join(records._norm_words(text))
    chans: List[str] = []

    def add(*cs):
        for c in cs:
            if c not in chans:
                chans.append(c)

    for m in _CHANNEL_STOP.finditer(t):
        what = m.group("what")
        if what in ("text", "texts", "texting", "txt", "sms"):
            add("sms")
        elif what in ("call", "calls", "calling", "phone"):
            add("call", "sms")
        elif what in ("email", "emails", "emailing", "e mail"):
            add("email")
        elif what == "whatsapp":
            add("whatsapp")
        else:
            add("sms", "whatsapp")
    rest = _CHANNEL_STOP.sub(" ", t)
    if re.search(r"\bdnc\b", rest) and not _GENERIC_STOP.search(re.sub(r"\bdnc\b", " ", rest)):
        add("call", "sms")
        rest = re.sub(r"\bdnc\b", " ", rest)
    if _GENERIC_STOP.search(rest) or not chans:
        return ["all"]
    return chans


def note_stop(texts: List[str], keywords: List[str]) -> Optional[Dict[str, object]]:
    """A stop written in words in a note, a vCard NOTE or a tag, read with the same stop-word reader
    ios_optout.py --said uses (records.optout_verdict, as the agent's own words), piece by piece and whole.
    {"verdict": "yes" | "maybe", "matched": the stop words only, "channels": what it stops}, or None.
    "yes" is a plain stop ("do not call", "STOP", "asked me not to text her"); "maybe" needs the agent
    ("Texted STOP on 10/2", "DNC", "remove"). Never returns the note itself."""
    best: Optional[Dict[str, object]] = None
    stop_texts: List[str] = []
    for text in texts:
        text = " ".join(str(text or "").split())
        if not text:
            continue
        pieces = [text] + [p for p in (x.strip() for x in _NOTE_SPLIT.split(text)[::2]) if p and p != text]
        hit_here = False
        for piece in pieces:
            v = records.optout_verdict(piece, keywords, relayed=True)
            verdict, matched = v.get("opt_out"), v.get("matched") or ""
            if verdict == "no":
                m = _NOTE_STOPISH.search(piece)
                if not m:
                    continue
                verdict, matched = "maybe", m.group(0)
            hit_here = True
            if best is None or (verdict == "yes" and best["verdict"] != "yes"):
                best = {"verdict": verdict, "matched": " ".join(str(matched).split())}
        if hit_here:
            stop_texts.append(text)
    if best is None:
        return None
    best["channels"] = note_channels(" ".join(stop_texts))
    return best


def normalize(table: Table, mapping: Mapping, on_file: Optional[OnFile] = None,
              today: Optional[date] = None, source_label: str = "") -> List[Dict[str, object]]:
    """Each row in the import shape (see ios_import.py for the JSON), with its warnings.
    Consent is always blank: nothing in a file counts as consent here."""
    on_file = on_file or OnFile(None)
    today = today or date.today()
    out: List[Dict[str, object]] = []
    seen_phone: Dict[str, int] = {}
    seen_email: Dict[str, int] = {}
    date_col = mapping.first("date_in")
    unnamed = [c for c in table.extra_columns if c not in mapping.agent_named]
    for (row_no, row), info in zip(table.rows, table.extra):
        warnings: List[Dict[str, object]] = [dict(w) for w in (info.get("warnings") or [])]
        first = " ".join(_cell(row, mapping.fields.get("first_name", [])))
        last = " ".join(_cell(row, mapping.fields.get("last_name", [])))
        full = _one(row, mapping.fields.get("name", []))
        if not (first or last) and full:
            first, last = split_name(full)
        company = _one(row, mapping.fields.get("company", []))
        phones, bad_phones = phones_from(_cell(row, mapping.fields.get("mobile", []))
                                         + _cell(row, mapping.fields.get("phone", [])))
        emails, bad_emails = emails_from(_cell(row, mapping.fields.get("email", [])))
        state_raw = _one(row, mapping.fields.get("state", []))
        state = state_code(state_raw) if state_raw else ""
        notes, private_kinds = scrub_notes(" ".join(_cell(row, mapping.fields.get("notes", []))))
        if private_kinds:
            warnings.append(_warn("notes_private_dropped", "I left part of the notes out because it held %s. That "
                                                           "only goes in a household file's private fields, never "
                                                           "in a lead's notes." % _and(private_kinds),
                                  kinds=list(private_kinds)))
        wide = [c for c in unnamed if str(row.get(c) or "").strip()]
        if wide:
            warnings.append(_warn("wider_than_header", "This row has a value past the last column name (in %s). "
                                                       "Ask the agent what that column holds and say so with "
                                                       "--column or --map; I won't add the row until then."
                                  % ", ".join(wide), columns=wide))
        product = _one(row, mapping.fields.get("product_interest", []))
        source = _one(row, mapping.fields.get("source", [])) or source_label
        date_in = ""
        if date_col:
            raw = str(row.get(date_col) or "").strip()
            if raw:
                d = parse_date(raw)
                if d is None:
                    warnings.append(_warn("date_in_unreadable", "I couldn't read the date \"%s\" in %s, so date_in "
                                                                "stays blank." % (raw, date_col)))
                elif d > today:
                    warnings.append(_warn("date_in_future", "The date in %s (%s) is after today, so date_in stays "
                                                            "blank." % (date_col, d.isoformat())))
                else:
                    date_in = d.isoformat()
        name = " ".join(x for x in (first, last) if x)
        record = {
            "row": row_no, "source_file": table.source_file,
            "first_name": first, "last_name": last,
            "phones": [format_phone(k) for k in phones], "emails": list(emails),
            "state": state, "date_in": date_in, "date_in_column": date_col if date_in else "",
            "product_interest": product, "source": source, "notes": notes,
            "consent_sms": "", "consent_call": "", "consent": "unknown",
            "dnc_status": "", "warnings": warnings,
        }
        if company:
            record["company"] = company
        if "given_row" in info:
            record["given_row"] = info["given_row"]
        if not name and not phones and not emails:
            warnings.append(_warn("empty_row", "No name, phone or email in this row, so there's nothing to import."))
        elif not name:
            warnings.append(_warn("no_name", "No name, only contact details. Ask the agent who this is."))
        if bad_phones:
            warnings.append(_warn("phone_unreadable", "Couldn't read %s as a US phone number, so it wasn't kept."
                                  % ", ".join('"%s"' % b for b in bad_phones)))
        if bad_emails:
            warnings.append(_warn("email_unreadable", "Couldn't read %s as an email address, so it wasn't kept."
                                  % ", ".join('"%s"' % b for b in bad_emails)))
        if state_raw and not state:
            warnings.append(_warn("no_state", "The state \"%s\" isn't a US state I know, so state is blank. Ask the "
                                              "agent before any call or text: the state decides the calling rules."
                                  % state_raw))
        elif not state:
            warnings.append(_warn("no_state", "No state. Ask the agent before any call or text: the state decides "
                                              "the calling rules."))
        if not phones and not emails and (name or company):
            warnings.append(_warn("no_phone_or_email", "No phone and no email, so there's no way to reach them yet."))
        if looks_like_business(name) or (company and not name):
            warnings.append(_warn("looks_like_business", "This looks like a business, not a person (%s). Ask the "
                                                         "agent whether it belongs in the book."
                                  % (name or company)))
        dup = None
        for k in phones:
            if k in on_file.by_phone:
                dup = (on_file.by_phone[k], "phone %s" % format_phone(k))
                break
        if dup is None:
            for k in emails:
                if k in on_file.by_email:
                    dup = (on_file.by_email[k], "email %s" % k)
                    break
        if dup is not None:
            person, how = dup
            warnings.append(_warn("duplicate_on_file", "Already on file as %s%s (same %s). I won't add them again "
                                                       "unless the agent says to."
                                  % (person.person_id or "a record", " (%s)" % person.name if person.name else "",
                                     how), person_id=person.person_id))
        elif name and identity.name_key(name) in on_file.by_name:
            ids = [p.person_id for p in on_file.by_name[identity.name_key(name)]]
            warnings.append(_warn("same_name_on_file", "Someone called %s is already on file (%s), with a different "
                                                       "phone and email. Check it isn't the same person."
                                  % (name, ", ".join(i for i in ids if i) or "no id"), person_ids=ids))
        earlier = next((seen_phone[k] for k in phones if k in seen_phone), None) or \
            next((seen_email[k] for k in emails if k in seen_email), None)
        if earlier is not None:
            warnings.append(_warn("duplicate_in_file", "Same phone or email as row %s in this file." % earlier,
                                  row=earlier))
        for k in phones:
            seen_phone.setdefault(k, row_no)
        for k in emails:
            seen_email.setdefault(k, row_no)
        out.append(record)
    return out


# ---------------------------------------------------------------- ids and writing


_ID_SPLIT = re.compile(r"^(.*?)(\d+)$")


def next_lead_ids(existing: List[str], taken: set, count: int) -> List[str]:
    """count fresh ids in the folder's own pattern: the prefix most lead ids use, numbered on from the
    highest one with the same zero padding ("PA-L-003" -> "PA-L-004"). "L-0001" for an empty list.
    Never an id that's already taken anywhere in the folder."""
    groups: Dict[str, List[Tuple[int, int]]] = {}
    order: List[str] = []
    for lid in existing:
        m = _ID_SPLIT.match(str(lid or "").strip())
        if not m:
            continue
        prefix, num = m.group(1), m.group(2)
        if prefix not in groups:
            order.append(prefix)
        groups.setdefault(prefix, []).append((int(num), len(num)))
    if groups:
        prefix = max(order, key=lambda p: (len(groups[p]), order.index(p)))
        nums = groups[prefix]
        n = max(x[0] for x in nums)
        width = max(x[1] for x in nums)
    else:
        prefix, n, width = "L-", 0, 4
    taken = set(taken) | set(existing)
    out: List[str] = []
    while len(out) < count:
        n += 1
        cand = "%s%0*d" % (prefix, width, n)
        if cand not in taken:
            out.append(cand)
            taken.add(cand)
    return out


def lead_row(rec: Dict[str, object], lead_id: str) -> Dict[str, str]:
    """The leads/open-leads.csv row for one normalized record. Consent stays blank (unknown)."""
    return {
        "lead_id": lead_id, "date_in": str(rec.get("date_in") or ""), "source": str(rec.get("source") or ""),
        "cost": "", "first_name": str(rec.get("first_name") or ""), "last_name": str(rec.get("last_name") or ""),
        "phone": " / ".join(rec.get("phones") or []), "email": " / ".join(rec.get("emails") or []),
        "state": str(rec.get("state") or ""), "product_interest": str(rec.get("product_interest") or ""),
        "consent_sms": "", "consent_call": "", "consent_date": "", "consent_source": "", "consent_wording_ref": "",
        "dnc_status": str(rec.get("dnc_status") or ""), "status": "new", "next_step": "", "next_step_date": "",
        "notes": str(rec.get("notes") or ""),
    }


def apply_stops(row: Dict[str, str], stop_channels: List[str]) -> Dict[str, str]:
    """What the stops on file change on a new lead row, the same way an opt-out changes an existing one
    (records._lead_row_changes): consent no for texts and calls stopped, status opted_out only for "all"."""
    if not stop_channels:
        return row
    expanded: List[str] = []
    for ch in stop_channels:
        for c in records.channels_for(ch):
            if c not in expanded:
                expanded.append(c)
    set_status = "all" in stop_channels
    sales_stop = any(ch != "email" for ch in stop_channels)
    row.update(records._lead_row_changes(row, expanded, set_status, sales_stop))
    return row


def _csv_text(rows: List[List[str]], delimiter: str) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n", delimiter=delimiter)
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def read_leads(data_dir) -> Tuple[str, List[str], str, List[Dict[str, str]]]:
    """(file text, header, delimiter, rows) of leads/open-leads.csv. A missing file gives ("", the standard
    header, ",", [])."""
    path = Path(data_dir) / LEADS_FILE
    if not path.is_file():
        return "", list(LEAD_HEADER), ",", []
    text = records._decode(records._read_bytes(path), path)
    lines = text.splitlines(True)
    start = 0
    while start < len(lines) and records._blank(lines[start]):
        start += 1
    if start >= len(lines):
        return text, list(LEAD_HEADER), ",", []
    delimiter = records._sniff_delimiter(lines[start])
    header = records._header_cells(lines[start], delimiter)
    rows = records._parse_csv_text(text, path, None)
    return text, header, delimiter, rows


def append_leads(data_dir, new_rows: List[Dict[str, str]], taken_ids: set, tries: int = 3,
                 lock_timeout: float = 15.0) -> List[str]:
    """Add rows to leads/open-leads.csv with fresh ids, in one safe whole-file write (a temp file swapped
    in, or a checked in-place write where the folder refuses the swap; paths.write_text_safely). It holds
    the same lock every other writer of the file takes (paths.file_lock, as records._rewrite_csv does for
    ios_optout.py and ios_consent.py), so an opt-out saved at the same moment can't be lost. If the file
    still changed while we worked, start over from the new contents. Returns the ids given, in order.
    Free text that would run as a spreadsheet formula gets a leading '. Raises TimeoutError (an OSError)
    when another writer holds the lock too long."""
    path = Path(data_dir) / LEADS_FILE
    with paths.file_lock(path, timeout=lock_timeout):
        for _attempt in range(max(1, tries)):
            text, header, delimiter, rows = read_leads(data_dir)
            existing = [str(r.get("lead_id") or "").strip() for r in rows]
            ids = next_lead_ids([e for e in existing if e], taken_ids, len(new_rows))
            lines: List[List[str]] = []
            for rid, row in zip(ids, new_rows):
                full = dict(row)
                full["lead_id"] = rid
                lines.append([records._defuse(c, str(full.get(c) or "")) for c in header])
            body = _csv_text(lines, delimiter)
            if records._blank(text):
                new_text = _csv_text([header], delimiter) + body
            else:
                new_text = text if text.endswith(("\n", "\r")) else text + "\n"
                new_text = new_text + body
            # Re-read right before the swap: if a writer without the lock changed it, go round again.
            current = records._decode(records._read_bytes(path), path) if path.is_file() else ""
            if current != text:
                continue
            paths.write_text_safely(path, new_text)
            return ids
    raise OSError("leads/open-leads.csv kept changing while I tried to add the rows")


# Public names for helpers other tools reuse (lead-engine). The underscore names stay as aliases.
norm_header, guess_flag, warn = _norm_header, _guess_flag, _warn
