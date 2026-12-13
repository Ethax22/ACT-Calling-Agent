# ACT ERP lookup (records, caller identity, transfer numbers)

Private service used by the phone agent, and by the website bot's marks and attendance lookups (through
rag-backend). `erp.db`, `raw/` and any real contacts CSV hold student data — never commit or share them.

## What is in `erp.db` now (2026-12-13)
The **first-year package** (batch 2026, semester 1): 763 students in 15 sections, their dates of birth, the
sheet's phone numbers as **parent** contacts, IA TEST-1 and IA TEST-2 marks, and attendance for 06-07-2026 to
12-12-2026. There are **no faculty** yet. There are no fake contacts any more.

## Loading data
**First-year package** (a zip of PDFs plus the records sheet):
```
python ingest_first_year.py --source "package.zip" --records "records.xls" --dry      # parse and report only
python ingest_first_year.py --source "package.zip" --records "records.xls" --replace  # clear and reload
```
The top of `ingest_first_year.py` lists the rules (absent marks, missing marks, the section, what a scanned PDF
needs). Read the notes it prints before loading: they name every student or file that needed a decision.

**Older layout** (the CSE/ECE marks and attendance PDFs): drop the PDFs in `raw/` and run `python ingest.py`
(replaces rows for the same programme/batch/section/exam/period).

Only the newest exam (highest semester, then highest test number: IA TEST-2 after IA TEST-1) and the newest
attendance period (by its end date) are read; older ones stay in the database. Exams are spoken as
"Internal Assessment Test 1".

## Faculty
Faculty come from `faculty.csv` (`faculty_id,name,phone,active`) and `faculty_classes.csv`
(`faculty_id,programme,batch,section`, one row per class they are in charge of; programme as stored, e.g. `CSE`,
`AIDS`, `ECE`). Load them without touching the students' contacts and dates of birth:
```
python load_contacts.py --faculty faculty.csv faculty_classes.csv
```
**Faculty lookup (`/class`):** the caller's number must belong to an active faculty member AND the faculty ID they give
must be that member's (second factor, like a student's date of birth; three wrong tries lock the number for an hour).
With one class it answers for that class; with several and no `class_name`, it returns `choose_class` with the list,
and `class_name` in the caller's words ("CSE 2023", "fourth year ECE", "section A") picks one.

`load_contacts.py contacts.csv verification.csv [faculty.csv faculty_classes.csv]` replaces contacts and dates of
birth too; `--fake` writes made-up contacts and refuses to run unless `ERP_DB` points at a copy.

## Who can hear what
- **Students and parents:** marks and attendance need the student's **register number and date of birth**. The calling
  number is only a hint (it gives the role). A parent contact has no first name (the parent's own name is not known).
- Three wrong tries on one register number lock it for an hour, from any phone; a locked number or register number gets
  "I can't verify this right now". Every lookup is written to the audit table (no marks or attendance values logged).
- The website bot (typed chat and voice) asks for the same two details and calls `/student` with no caller number.

## Run
```
set ERP_API_KEY=<long random secret>
uvicorn api:app --host 0.0.0.0 --port 8100
python test_api.py        # builds its own throwaway database from made-up data; never touches erp.db
```
For Indus to reach it during testing: `ngrok http 8100`. For real use, host with a stable HTTPS URL.

## Indus API Tools (Tools tab -> custom API tool, all POST, header `Authorization: Bearer <ERP_API_KEY>`)
| Tool | URL | Body fields |
|---|---|---|
| `identify_caller` | `/identify` | `caller_number` (from the call variable) |
| `get_student_report` | `/student` | `caller_number`, `reg_no`, `date_of_birth` as **DD-MM-YYYY**, `topic` = marks/attendance/both, `subject` (optional) |
| `get_class_summary` | `/class` | `caller_number`, `faculty_id`, `topic` = low_attendance/marks_summary, `class_name` (optional) |

**Changed 2026-10-21:** `/class` now needs `faculty_id`. The Indus agent's `get_class_summary` tool does not send it,
so faculty lookups through Indus get `need_details` until that tool gets the field (students and parents unaffected).

Agent instructions to add: call identify_caller at the start; only offer marks/attendance if role is
student/parent/faculty; ask for register number and date of birth first and convert the date to DD-MM-YYYY;
read `speech` back as-is, never add or guess numbers; on any status other than `ok` say the `speech` text and
offer a human transfer; never read register numbers or marks to anyone not verified.
