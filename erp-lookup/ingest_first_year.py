"""Load a college results package (attendance PDFs, IA TEST marks PDFs, and the student records sheet)
into erp.db.

Written 2026-12-13 for the first-year package (batch 2026, semester 1): a zip holding three zips of PDFs
(attendance, IAT-1, IAT-2) and a records sheet (.xls/.xlsx/.csv) with register number, name, date of
birth and a phone number. Older layouts (the CSE/ECE marks PDFs) are still read by ingest.py.

    python ingest_first_year.py --source "package.zip" --records "records.xls" --dry      # parse only
    python ingest_first_year.py --source "package.zip" --records "records.xls"            # load into an EMPTY erp.db
    python ingest_first_year.py --source "package.zip" --records "records.xls" --replace  # clear and reload

--source can be given more than once and may be a zip (nested zips are opened), or a folder of PDFs.
PDFs are told apart by their content, not their names. A PDF with no text layer (a scanned page) cannot be
read here and is listed as skipped; give its marks yourself with --extra-marks (below) or leave them out.

What goes in
  students, verification (date of birth as DDMMYYYY), contacts (the sheet's phone as a PARENT contact,
  linked to the student; blank or non-10-digit numbers are skipped), courses, marks, marks_result and
  attendance / attendance_summary. Faculty are not touched (see load_contacts.py --faculty).

Rules (decided with Prakash, 2026-12-13)
  * Students are matched on register number only; names come from the sheet (the PDFs spell some differently).
  * "AB" (absent) = no test mark, absent flag set; the "-1" / "-0" placeholders printed for absent students become 0.
  * "- - -" (nothing recorded) = no marks row at all, so the agent never reads out a blank mark.
  * The printed result is kept as given ("P" = 0 failed courses, a number = failed courses). A student absent
    for everything (result "AB") is stored as failing every course of that exam.
  * A register number found in a PDF but not in the sheet is still loaded (as a student, without a date of
    birth, so nobody can be verified as them).
  * The section comes from the PDF headers; a department with no section letter is "A".
  * Students with no marks row for an exam simply have none for it; no attendance file for a department means
    no attendance rows for it.

--extra-marks FILE.json supplies marks that could not be read from a scanned PDF, as
  {"exam": "IA TEST-2", "codes": ["26HS101", ...], "rows": {"312826999001": ["62","70","65", ... 15 values ..., "P"]}}
  where each row is test, CTA, total for every course in order, then the printed result.
"""
import argparse
import csv
import glob
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

import pdfplumber

from ingest import DB_PATH, SCHEMA

CODE = re.compile(r"\b\d\d[A-Z]{2}\d{3}\b")
TABLES = ["students", "verification", "contacts", "courses", "marks", "marks_result", "attendance", "attendance_summary"]
ATT_FULL = re.compile(r"^(\d+) (\d{12}) (.+?) ((?:\d+ / \d+ [\d.]+ )+)(\d+) / (\d+) (\d+) / (\d+) ([\d.]+)$")
ATT_DATA = re.compile(r"^((?:\d+ / \d+ [\d.]+ )+)(\d+) / (\d+) (\d+) / (\d+) ([\d.]+)$")
ATT_HEAD = re.compile(r"^(\d+) (\d{12}) ([A-Z][A-Z .'-]*)$")
MARKS_ROW = re.compile(r"^(\d+) (\d{12}) (.+)$")


# ------------------------------------------------------------------ finding the PDFs
def collect_pdfs(sources: list[str], work: Path) -> list[Path]:
    """Every PDF under the sources; zips (also zips inside zips) are extracted into `work`."""
    found, queue = [], [Path(s) for s in sources]
    while queue:
        p = queue.pop()
        if p.is_dir():
            queue += list(p.rglob("*.zip")) + [x for x in p.rglob("*.pdf")]
        elif p.suffix.lower() == ".zip":
            dest = work / f"z{len(list(work.iterdir()))}"
            dest.mkdir()
            with zipfile.ZipFile(p) as z:
                z.extractall(dest)
            queue += [x for x in dest.rglob("*") if x.suffix.lower() in (".zip", ".pdf")]
        elif p.suffix.lower() == ".pdf":
            found.append(p)
    return sorted(set(found))


def pdf_lines(path: Path) -> list[str]:
    with pdfplumber.open(path) as pdf:
        return [ln for pg in pdf.pages for ln in (pg.extract_text() or "").split("\n")]


# ------------------------------------------------------------------ the records sheet
def read_records(path: Path) -> list[dict]:
    """Rows with programme, reg, name, dob, phone, from .xls / .xlsx / .csv (found by column name)."""
    suffix = path.suffix.lower()
    if suffix == ".xls":
        import xlrd

        sh = xlrd.open_workbook(str(path), ignore_workbook_corruption=True).sheet_by_index(0)
        grid = [[str(sh.cell_value(r, c)).strip() for c in range(sh.ncols)] for r in range(sh.nrows)]
    elif suffix == ".xlsx":
        import openpyxl

        ws = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
        grid = [[("" if v is None else str(v).strip()) for v in row] for row in ws.iter_rows(values_only=True)]
    else:
        with path.open(newline="", encoding="utf-8-sig") as f:
            grid = [[c.strip() for c in row] for row in csv.reader(f)]
    head = [h.lower() for h in grid[0]]

    def col(*words):
        for i, h in enumerate(head):
            if any(w in h for w in words):
                return i
        raise SystemExit(f"The records sheet has no column like {words}: columns are {grid[0]}")

    ci = dict(prog=col("programme"), reg=col("register", "reg"), name=col("name"), dob=col("dob", "birth"), phone=col("phone", "mobile"))
    out = []
    for row in grid[1:]:
        if len(row) <= max(ci.values()) or not re.fullmatch(r"\d{12}", row[ci["reg"]]):
            continue
        out.append({k: row[i] for k, i in ci.items()})
    return out


def dob_digits(text: str) -> str | None:
    """'13-05-2008' (or / or .) -> '13052008', or None if it is not a day-month-year date."""
    m = re.fullmatch(r"(\d{1,2})\D(\d{1,2})\D(\d{4})", text.strip())
    if not m or not (1 <= int(m.group(1)) <= 31 and 1 <= int(m.group(2)) <= 12):
        return None
    return f"{int(m.group(1)):02d}{int(m.group(2)):02d}{m.group(3)}"


# ------------------------------------------------------------------ attendance PDFs
def parse_attendance(lines: list[str]):
    blob = "\n".join(lines)
    section = (re.search(r"SECTION : (\w+)", blob) or [None, "A"])[1]
    period = re.search(r"FROM (\S+) TO (\S+)", blob)
    batch = re.search(r"BATCH : (\d+)", blob)
    head = next((ln for ln in lines if ln.startswith("S.No Reg. No.")), "")
    codes = CODE.findall(head)
    names = {}
    for ln in lines:
        m = re.match(r"^\d+ ([A-Z0-9]{6,7}) (.+?) ((?:Dr|Mr|Mrs|Ms|Prof)\..+?) \d+$", ln.strip())
        if m:
            names[m.group(1)] = m.group(2).title()
    rows, pending = {}, None
    for ln in lines:
        ln = ln.strip()
        m = ATT_FULL.match(ln)
        if m:
            reg, cells, rest = m.group(2), m.group(4), m.groups()[4:]
        elif ATT_HEAD.match(ln):  # the name is long: the numbers come after a page break
            pending = ATT_HEAD.match(ln).group(2)
            continue
        elif pending and ATT_DATA.match(ln):
            m2 = ATT_DATA.match(ln)
            reg, cells, rest, pending = pending, m2.group(1), m2.groups()[1:], None
        else:
            continue
        cl = re.findall(r"(\d+) / (\d+) ([\d.]+)", cells)
        if len(cl) != len(codes):
            raise SystemExit(f"attendance row {reg}: {len(cl)} subjects but the header lists {len(codes)}")
        rows[reg] = dict(cells=list(zip(codes, cl)), other=(int(rest[0]), int(rest[1])),
                         total=(int(rest[2]), int(rest[3])), pct=float(rest[4]))
    return dict(section=section, period=f"{period.group(1)} to {period.group(2)}" if period else None,
                batch=batch.group(1) if batch else None, names=names, rows=rows)


# ------------------------------------------------------------------ marks PDFs
def parse_marks(lines: list[str]):
    blob = "\n".join(lines)
    exam = re.search(r"CONTINUOUS LEARNING ASSESSMENT : (.+)", blob).group(1).strip()
    sec = re.search(r"\[SECTION : (\w+)\]", blob)
    hb = re.search(r"BATCH : (\d+) PROGRAMME : .+? SEMESTER : (\d+)", blob)
    codes = next((ln.split() for ln in lines if re.fullmatch(r"(?:[A-Z0-9]{5,8} ?)+", ln.strip()) and CODE.search(ln)), [])
    rows = {}
    for ln in lines:
        m = MARKS_ROW.match(ln.strip())
        if not m:
            continue
        toks = m.group(3).split()
        if len(toks) < 3 * len(codes) + 2:
            raise SystemExit(f"marks row {m.group(2)}: too few values: {ln}")
        n = 3 * len(codes)
        rows[m.group(2)] = dict(vals=toks[-(n + 1):-1], res=toks[-1], name=" ".join(toks[:-(n + 1)]))
    return dict(exam=exam, section=sec.group(1) if sec else "A", batch=hb.group(1) if hb else None,
                semester=hb.group(2) if hb else "1", codes=codes, rows=rows)


# ------------------------------------------------------------------ build and load
def build(args) -> tuple[dict, list[str]]:
    notes: list[str] = []
    work = Path(tempfile.mkdtemp(prefix="erp-ingest-"))
    records = read_records(Path(args.records))
    sheet = {r["reg"]: r for r in records}
    prefix_prog = {}
    for pr in {(r["reg"][6:9], r["prog"].split("-")[-1].upper()) for r in records}:
        prefix_prog.setdefault(pr[0], pr[1])
    prog_of = lambda reg: (sheet[reg]["prog"].split("-")[-1].upper() if reg in sheet else prefix_prog.get(reg[6:9], "UNKNOWN"))

    att, marks, sections, course_names, period, batch = {}, {}, {}, {}, None, None
    for pdf in collect_pdfs(args.source, work):
        lines = pdf_lines(pdf)
        text = "\n".join(lines)
        if not text.strip():
            notes.append(f"SKIPPED (scanned, no text layer): {pdf.name}")
            continue
        if "ATTENDANCE" in text and "S.No Reg. No." in text:
            a = parse_attendance(lines)
            period, batch = a["period"] or period, a["batch"] or batch
            course_names.update(a["names"])
            for reg, row in a["rows"].items():
                att[reg] = row
                sections.setdefault(reg, set()).add(a["section"])
        elif "CONTINUOUS LEARNING ASSESSMENT" in text:
            mk = parse_marks(lines)
            batch = mk["batch"] or batch
            for reg, row in mk["rows"].items():
                marks.setdefault(mk["exam"], {})[reg] = dict(row, codes=mk["codes"], semester=mk["semester"])
                sections.setdefault(reg, set()).add(mk["section"])
        else:
            notes.append(f"SKIPPED (not an attendance or marks report): {pdf.name}")
    if args.extra_marks:
        ex = json.load(open(args.extra_marks, encoding="utf-8"))
        for reg, toks in ex["rows"].items():
            marks.setdefault(ex["exam"], {})[reg] = dict(vals=toks[:-1], res=toks[-1], name="", codes=ex["codes"], semester="1")
            sections.setdefault(reg, set()).add("A")
    if not (att or marks):
        raise SystemExit("No attendance or marks reports were found in --source.")
    batch = batch or "2026"
    clash = {r: s for r, s in sections.items() if len(s) > 1}
    if clash:
        notes.append(f"section differs between files for {len(clash)} students (first one used): {list(clash)[:5]}")
    section_of = lambda reg: sorted(sections.get(reg, {"A"}))[0]

    students, verification, contacts = [], [], []
    all_regs = set(sheet) | set(att) | {r for e in marks.values() for r in e}
    for reg in sorted(all_regs):
        if reg in sheet:
            name = sheet[reg]["name"].title()
        else:
            name = next((e[reg]["name"] for e in marks.values() if reg in e and e[reg]["name"]), reg).title()
            notes.append(f"in the PDFs but not in the records sheet (loaded, no date of birth): {reg} {name}")
        prog = prog_of(reg)
        students.append((reg, name, prog, batch, section_of(reg)))
        if reg in sheet:
            d = dob_digits(sheet[reg]["dob"])
            if d:
                verification.append((reg, d))
            else:
                notes.append(f"no usable date of birth: {reg} {name} ({sheet[reg]['dob']!r})")
            phone = re.sub(r"\D", "", sheet[reg]["phone"])
            if re.fullmatch(r"[6-9]\d{9}", phone):
                contacts.append((phone, "parent", f"Parent of {name}", reg, prog, batch, section_of(reg), 1))
            else:
                notes.append(f"no parent contact (phone {sheet[reg]['phone']!r}): {reg} {name}")

    mrows, mres = [], []
    num = lambda x: max(0, int(x)) if re.fullmatch(r"-?\d+", x) else 0
    for exam, by_reg in sorted(marks.items()):
        for reg, r in sorted(by_reg.items()):
            prog, sec = prog_of(reg), section_of(reg)
            v, codes = r["vals"], r["codes"]
            for i, code in enumerate(codes):
                t, c, total = v[3 * i:3 * i + 3]
                if all(not re.fullmatch(r"\d+", x) and x != "AB" for x in (t, c, total)):  # "- - -"
                    notes.append(f"no mark recorded, left out: {exam} {reg} {code}")
                    continue
                absent = int(t == "AB")
                mrows.append((reg, prog, batch, sec, r["semester"], exam, code, None if absent else num(t), num(c), num(total), absent))
            res = r["res"]
            mres.append((reg, exam, len(codes) if res == "AB" else (0 if res == "P" else int(res))))
    arows = [(reg, period, code, int(a), int(t), float(p)) for reg, d in att.items() for code, (a, t, p) in d["cells"] if int(t) > 0]
    asum = [(reg, period, d["other"][0], d["other"][1], d["total"][0], d["total"][1], d["pct"]) for reg, d in att.items()]
    data = dict(students=students, verification=verification, contacts=contacts, courses=sorted(course_names.items()),
                marks=mrows, marks_result=mres, attendance=arows, attendance_summary=asum)
    return data, notes


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", action="append", required=True, help="a zip (nested zips are fine) or a folder of PDFs; repeatable")
    ap.add_argument("--records", required=True, help="the student records sheet (.xls, .xlsx or .csv)")
    ap.add_argument("--extra-marks", help="JSON with marks read from a scanned PDF (see the top of this file)")
    ap.add_argument("--dry", action="store_true", help="parse and report only; write nothing")
    ap.add_argument("--replace", action="store_true", help="clear the tables this script fills, then load")
    args = ap.parse_args()

    data, notes = build(args)
    print({k: len(v) for k, v in data.items()})
    by_exam = Counter(r[5] for r in data["marks"])
    print("marks rows per exam:", dict(by_exam))
    for n in notes:
        print("note:", n)
    if args.dry:
        print("DRY RUN: nothing written.")
        return
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    if not args.replace and con.execute("SELECT COUNT(*) FROM students").fetchone()[0]:
        sys.exit("erp.db already holds students. Use --replace to clear and reload (faculty are kept).")
    with con:
        for t in TABLES:
            con.execute(f"DELETE FROM {t}")
        con.executemany("INSERT INTO students VALUES(?,?,?,?,?)", data["students"])
        con.executemany("INSERT INTO verification VALUES(?,?)", data["verification"])
        con.executemany("INSERT INTO contacts VALUES(?,?,?,?,?,?,?,?)", data["contacts"])
        con.executemany("INSERT INTO courses(code,name,faculty) VALUES(?,?,NULL)", data["courses"])
        con.executemany("INSERT INTO marks VALUES(?,?,?,?,?,?,?,?,?,?,?)", data["marks"])
        con.executemany("INSERT INTO marks_result VALUES(?,?,?)", data["marks_result"])
        con.executemany("INSERT INTO attendance VALUES(?,?,?,?,?,?)", data["attendance"])
        con.executemany("INSERT INTO attendance_summary VALUES(?,?,?,?,?,?,?)", data["attendance_summary"])
    print(f"LOADED into {DB_PATH}")


if __name__ == "__main__":
    main()
