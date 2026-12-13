"""The student the live scripts use, taken from the REAL erp-lookup database.

The live scripts used to play made-up callers (9000000001 ...), which no longer exist. They now use one real
student. By default (Prakash, 2026-12-13) that is the FIRST register number of CSE section A in erp.db. To use
another student:

    $env:LIVE_TEST_REG = "312826999001"      # PowerShell; any register number in erp.db

What the student's own details do when a script runs: they are said to the agent, so they are sent to Sarvam
(listening and answering) and, for answers heard aloud, to Cartesia, and they land in the call transcript and
recording under voice-pipeline/logs. The college has accepted this for real use (2026-12-13). Use a student
who agrees to it.

ERP_DB (optional) overrides the database path; the default is ../erp-lookup/erp.db next to this repo's folders.
"""
import os
import re
import sqlite3
import sys
from pathlib import Path

DB = Path(os.environ.get("ERP_DB") or Path(__file__).resolve().parents[2] / "erp-lookup" / "erp.db")
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
_TA_MONTHS = ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"]
_DIGITS = "zero one two three four five six seven eight nine".split()


class RealStudent:
    def __init__(self, reg: str, name: str, programme: str, dob: str, parent_phone: str | None):
        self.reg, self.name, self.programme, self.parent_phone = reg, name, programme, parent_phone
        self.day, self.month, self.year = int(dob[:2]), int(dob[2:4]), int(dob[4:])

    # the date of birth, said the ways a caller says it
    @property
    def dob_numeric(self) -> str:
        return f"{self.day:02d}-{self.month:02d}-{self.year}"

    @property
    def dob_english(self) -> str:
        return f"{self.day} {_MONTHS[self.month - 1]} {self.year}"

    @property
    def dob_tamil(self) -> str:
        return f"{_TA_MONTHS[self.month - 1]} {self.day}, {self.year}"

    @property
    def reg_spoken(self) -> str:
        """Digit by digit as words, for the synthetic voice ("three one two eight ...")."""
        return " ".join(_DIGITS[int(d)] for d in self.reg)

    @property
    def caller(self) -> str:
        """The number to call from: the student's parent contact if there is one (the agent then knows the
        role), else a number that is not on file."""
        return self.parent_phone or "9111111111"


def load() -> RealStudent:
    con = sqlite3.connect(DB)
    reg = os.environ.get("LIVE_TEST_REG", "").strip()
    if not reg:  # the default: the first register number of CSE section A
        first = con.execute("SELECT s.reg_no FROM students s JOIN verification v USING(reg_no) "
                            "WHERE s.programme='CSE' AND s.section='A' ORDER BY s.reg_no LIMIT 1").fetchone()
        if not first:
            sys.exit(f"No CSE section A student with a date of birth in {DB}; set LIVE_TEST_REG to a register number.")
        reg = first[0]
    if not re.fullmatch(r"\d{12}", reg):
        sys.exit("LIVE_TEST_REG must be a 12-digit register number. See live/real_student.py for what a test sends where.")
    row = con.execute("SELECT s.name, s.programme, v.dob FROM students s JOIN verification v USING(reg_no) WHERE s.reg_no=?", (reg,)).fetchone()
    if not row:
        sys.exit(f"{reg} is not in {DB} with a date of birth.")
    parent = con.execute("SELECT phone FROM contacts WHERE reg_no=? AND role='parent' AND active=1 LIMIT 1", (reg,)).fetchone()
    s = RealStudent(reg, row[0], row[1], row[2], parent[0] if parent else None)
    print(f"[live test student: {s.name} ({s.programme}); caller number {'the parent contact' if parent else 'an unlisted number'}]")
    return s


def faculty_loaded() -> bool:
    try:
        return sqlite3.connect(DB).execute("SELECT COUNT(*) FROM faculty").fetchone()[0] > 0
    except sqlite3.Error:
        return False
