"""Run: python test_api.py

Builds its OWN throwaway database in a temp folder (made-up students, contacts and faculty, never
real data) and points the API at it, so it never reads or writes erp.db. It writes test rows (a
second exam and attendance period, audit rows), which is why it must not run on the real database."""
import os
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
TMP = Path(tempfile.mkdtemp(prefix="erp-test-"))
os.environ["ERP_DB"] = str(TMP / "erp.db")
os.environ["ERP_API_KEY"] = "testkey"
os.environ.pop("ERP_TEST_CALLER", None)
sys.path.insert(0, str(HERE))

import ingest  # noqa: E402  (the schema)
import load_contacts  # noqa: E402

# ---- made-up data
load_contacts.write_fake(TMP / "fake")
load_contacts.load(TMP / "fake/contacts.csv", TMP / "fake/verification.csv",
                   TMP / "fake/faculty.csv", TMP / "fake/faculty_classes.csv")
db = sqlite3.connect(os.environ["ERP_DB"])
PERIOD = "01-09-2026 to 30-10-2026"
students = [  # reg, name, programme, batch, section
    ("312823104004", "Abinaya A", "CSE", "2023", "A"), ("312823104001", "Alumni Student", "CSE", "2023", "A"),
    ("312825104001", "Aaron Prince R", "CSE", "2025", "A"), ("312825104002", "Second Student", "CSE", "2025", "A"),
    ("312825104003", "Third Student", "CSE", "2025", "A"), ("312825106001", "Ece Student One", "ECE", "2025", "A"),
    ("312825106002", "Ece Student Two", "ECE", "2025", "A"),
]
db.executemany("INSERT INTO students VALUES(?,?,?,?,?)", students)
db.executemany("INSERT INTO courses(code,name,faculty) VALUES(?,?,NULL)",
               [("T101", "Test Maths"), ("T102", "Principles Of Management")])
for reg, _, prog, batch, sec in students:
    if batch == "2023":  # attendance only
        pct = 80.0 if reg.endswith("004") else 90.0
        db.execute("INSERT INTO attendance_summary VALUES(?,?,?,?,?,?,?)", (reg, PERIOD, 10, 10, 80, 100, pct))
        db.executemany("INSERT INTO attendance VALUES(?,?,?,?,?,?)",
                       [(reg, PERIOD, "T101", 40, 50, 80.0), (reg, PERIOD, "T102", 45, 50, 90.0)])
    else:  # marks only: IA TEST-1, semester 3
        db.executemany("INSERT INTO marks VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       [(reg, prog, batch, sec, "3", "IA TEST-1", "T101", 70, 80, 74, 0),
                        (reg, prog, batch, sec, "3", "IA TEST-1", "T102", 60, 90, 72, 0)])
        db.execute("INSERT INTO marks_result VALUES(?,?,?)", (reg, "IA TEST-1", 0))
db.commit()

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402

H = {"Authorization": "Bearer testkey"}
c = TestClient(api.app)


def post(path, **body):
    r = c.post(path, json=body, headers=H)
    return r.status_code, r.json()


def check(label, cond):
    print(("PASS " if cond else "FAIL ") + label)
    assert cond, label


check("no auth key rejected", c.post("/identify", json={}).status_code == 401)
check("identify student", post("/identify", caller_number="+91 90000 00001")[1]["role"] == "student")
s, r = post("/identify", caller_number="9000000002")
check("identify parent: role known, no first name (the parent's own name is not known)",
      r["role"] == "parent" and r["first_name"] == "")
check("identify student gives a first name", post("/identify", caller_number="9000000003")[1]["first_name"] == "Aaron")
check("identify unknown number", post("/identify", caller_number="9111111111")[1]["status"] == "unknown")
check("identify missing caller id", post("/identify", caller_number="")[1]["status"] == "unknown")
check("identify inactive contact => unknown", post("/identify", caller_number="9000000005")[1]["status"] == "unknown")

s, r = post("/student", caller_number="9000000001", reg_no="312823104004", date_of_birth="12 April 2005", topic="both")
check("unparseable DOB format fails closed", r["status"] == "verification_failed")
s, r = post("/student", caller_number="9000000001", reg_no="312823104004", date_of_birth="12-04-2005", topic="attendance")
check("student own attendance ok", r["status"] == "ok"); print("   ", r["speech"])
s, r = post("/student", caller_number="9000000002", reg_no="312823104004", date_of_birth="12/4/2005", topic="attendance", subject="Management")
check("parent child subject attendance ok", r["status"] == "ok"); print("   ", r["speech"])
s, r = post("/student", caller_number="9000000003", reg_no="312825104001", date_of_birth="2007-01-01", topic="marks")
check("student marks ok (YYYY-MM-DD dob)", r["status"] == "ok"); print("   ", r["speech"])
s, r = post("/student", caller_number="9000000003", reg_no="312823104004", date_of_birth="01-01-1999")
check("wrong DOB for another student fails", r["status"] == "verification_failed")
# 2026-10-23: the calling number is not a gate; register number + date of birth are the two factors.
s, r = post("/student", caller_number="9111111111", reg_no="312823104004", date_of_birth="12-04-2005", topic="attendance")
check("unregistered number with right reg no + DOB works", r["status"] == "ok")
s, r = post("/student", caller_number="", reg_no="312823104004", date_of_birth="12-04-2005", topic="attendance")
check("missing caller id with right reg no + DOB works (the website bot sends none)", r["status"] == "ok")
s, r = post("/student", caller_number="9111111111", reg_no="312823104004", date_of_birth="01-01-1999")
check("unregistered number with wrong DOB fails, no data", r["status"] == "verification_failed" and "Abinaya" not in str(r))
s, r = post("/student", caller_number="9111111111", reg_no="999999999999", date_of_birth="12-04-2005")
check("unknown reg no gives the same failure", r["status"] == "verification_failed")
s, r = post("/student", caller_number="9000000005", reg_no="312823104001", date_of_birth="02-02-2005")
check("left-college student refused", r["status"] == "verification_failed")

for _ in range(3):
    post("/student", caller_number="9000000003", reg_no="312825104001", date_of_birth="01-01-1999")
s, r = post("/student", caller_number="9000000003", reg_no="312825104001", date_of_birth="01-01-2007")
check("lockout after 3 failures, even with right DOB", r["status"] == "locked")
# lockout is also per register number, from any phone (the caller-ID gate used to slow guessing down)
for i in range(3):
    post("/student", caller_number=f"98000000{i:02d}", reg_no="312823104004", date_of_birth="01-01-1999")
s, r = post("/student", caller_number="9777777777", reg_no="312823104004", date_of_birth="12-04-2005")
check("lockout per register number, even from a new number", r["status"] == "locked")
db.execute("DELETE FROM audit"); db.commit()

check("exam name spoken in full", api.spoken_exam("IA TEST-1") == "Internal Assessment Test 1"
      and api.spoken_exam("IAT-2") == "Internal Assessment Test 2" and api.spoken_exam("MODEL EXAM") == "MODEL EXAM")

# ---- faculty: faculty ID is the second factor, classes come from faculty_classes
check("identify faculty from the faculty table", post("/identify", caller_number="9000000004")[1]["role"] == "faculty")
s, r = post("/class", caller_number="9000000004", topic="low_attendance")
check("faculty without an ID is asked for it, not failed", r["status"] == "need_details")
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1002", topic="low_attendance")
check("another faculty member's ID fails", r["status"] == "verification_failed")
s, r = post("/class", caller_number="9000000004", faculty_id="fac 1001", topic="low_attendance")
check("two classes and none named: list them", r["status"] == "choose_class" and len(r["classes"]) == 2); print("   ", r["speech"])
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1001", topic="marks_summary", class_name="ECE")
check("class chosen by programme", r["status"] == "ok" and r["class"].startswith("ECE")); print("   ", r["speech"])
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1001", topic="low_attendance", class_name="the 2023 batch")
check("class chosen by batch", r["status"] == "ok" and "CSE" in r["class"]); print("   ", r["speech"])
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1001", topic="", class_name="CSE")
check("no topic yet: ask which", r["status"] == "choose_topic")
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1001", topic="low_attendance", class_name="MECH 2020")
check("a class they don't have: list theirs", r["status"] == "choose_class")
s, r = post("/class", caller_number="9000000006", faculty_id="FAC1002", topic="marks_summary")
check("one class: used without asking", r["status"] == "ok" and "CSE" in r["class"]); print("   ", r["speech"])
s, r = post("/class", caller_number="9000000001", faculty_id="FAC1001", topic="low_attendance")
check("student cannot use /class", r["status"] == "not_authorised")
for _ in range(3):
    post("/class", caller_number="9000000006", faculty_id="WRONG1", topic="low_attendance")
s, r = post("/class", caller_number="9000000006", faculty_id="FAC1002", topic="low_attendance")
check("faculty lockout after 3 wrong IDs, even with the right one", r["status"] == "locked")

# ---- matching and year of study (October 2026: batch 2023 is fourth year, 2025 second year)
oct26 = date(2026, 10, 21)
classes = [{"programme": "CSE", "batch": "2023", "section": "A"}, {"programme": "ECE", "batch": "2025", "section": "A"}]
check("year of study", api.year_of_study("2023", oct26) == 4 and api.year_of_study("2025", oct26) == 2)
check("match by year words", api.match_class("fourth year", classes, oct26)["programme"] == "CSE")
check("match by 'second year ECE'", api.match_class("second year ECE", classes, oct26)["programme"] == "ECE")
check("ambiguous section only", api.match_class("section A", classes, oct26) is None)
check("label", api.class_label(classes[0], oct26) == "CSE fourth year, 2023 batch, section A")

# ---- only the newest exam and attendance period are read
db.execute("""INSERT OR REPLACE INTO marks SELECT reg_no, programme, batch, section, semester, 'IA TEST-2', course_code,
              test, cta, 99, absent FROM marks WHERE exam='IA TEST-1'""")
db.execute("INSERT OR REPLACE INTO marks_result SELECT reg_no, 'IA TEST-2', 0 FROM marks_result WHERE exam='IA TEST-1'")
db.execute("""INSERT OR REPLACE INTO attendance_summary SELECT reg_no, '01-11-2026 to 30-11-2026', other_attended, other_total,
              attended, total, 100.0 FROM attendance_summary""")
db.commit()
db.execute("DELETE FROM audit"); db.commit()
s, r = post("/student", caller_number="9000000003", reg_no="312825104001", date_of_birth="01-01-2007", topic="marks")
check("student marks: newest exam only", "Internal Assessment Test 2 marks" in r["speech"] and "Test 1" not in r["speech"]
      and r["speech"].count("99 out of 100") == r["speech"].count("out of 100")); print("   ", r["speech"])
s, r = post("/class", caller_number="9000000006", faculty_id="FAC1002", topic="marks_summary")
n = db.execute("SELECT COUNT(*) FROM students WHERE programme='CSE' AND batch='2025' AND section='A'").fetchone()[0]
check("class marks: newest exam, nobody counted twice", "Internal Assessment Test 2" in r["speech"] and f"of {n} students" in r["speech"]); print("   ", r["speech"])
# In the made-up data the 2023 class has attendance only and the 2025 classes marks only.
s, r = post("/class", caller_number="9000000004", faculty_id="FAC1001", topic="low_attendance", class_name="CSE")
check("class attendance: newest period only", "no students are below 75" in r["speech"]); print("   ", r["speech"])
check("period ranked by end date, not text", api.latest_period(["15-09-2026 to 30-09-2026", "01-12-2026 to 31-12-2026"]).startswith("01-12"))
leaked = db.execute("SELECT COUNT(*) FROM audit WHERE result NOT IN ('ok','not_authorised','verification_failed','locked_out')").fetchone()[0]
print("audit rows:", db.execute("SELECT COUNT(*) FROM audit").fetchone()[0])
print("ALL PASSED")
