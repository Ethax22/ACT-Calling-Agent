# Testing the inbound phone agent on this machine

## Start

One command, from `C:\ACT-Calling-Agent` in PowerShell (three windows open; wait about 30 seconds):

```powershell
powershell -ExecutionPolicy Bypass -File .\start-local.ps1
```

Then open `http://127.0.0.1:8002/test` in Chrome or Edge. Use headphones. Pick the caller number, press **Call**, allow the microphone.

Check that all three answer: `http://127.0.0.1:8100/health`, `http://127.0.0.1:8000/health`, `http://127.0.0.1:8002/health` (each shows `ok`).

**Stop:** close the three windows. **Restart one service** after a code change: close its window, run the matching line below in a new PowerShell window.

```powershell
# erp-lookup (records, caller identity, transfer numbers)  :8100
cd C:\ACT-Calling-Agent\erp-lookup
C:\ACT-Calling-Agent\phone-agent\venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8100

# rag-backend (the shared brain)  :8000
cd C:\ACT-Voice-Assistant\rag-backend
.\venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000

# phone-agent (the call + the test page)  :8002
cd C:\ACT-Calling-Agent\phone-agent
.\venv\Scripts\python.exe -m uvicorn server:app --host 127.0.0.1 --port 8002
```

The keys come from `C:\ACT-Calling-Agent\.env` (and `voice-pipeline\.env` for anything missing). If a port says "address already in use", an older copy is still running: close its window.

## Caller numbers and data

`erp-lookup/erp.db` holds the **real first-year data** (batch 2026): students with their dates of birth, IA TEST-1 and IA TEST-2 marks, and attendance for 06-07-2026 to 12-12-2026. The sheet's phone numbers are loaded as **parent** contacts. There are **no fake contacts and no faculty** in it any more.

- **Any number works for records.** Marks and attendance need the student's **register number and date of birth**; the calling number only gives the role. Type any number in the Caller box (for example 9111111111 for an unknown caller).
- **To be recognised as a parent**, type that parent's number from the sheet. The bot then knows the role but has no first name for a parent.
- **Pick a student to test with.** This prints one real student's register number and date of birth on your screen only (use a student you are allowed to look at): `python -I -X utf8 -c "import sqlite3; c=sqlite3.connect(r'C:\ACT-Calling-Agent\erp-lookup\erp.db'); print(c.execute(\"select s.reg_no, s.name, s.programme, v.dob from students s join verification v using(reg_no) where s.programme='CSE' limit 1\").fetchone())"` (the date of birth is printed as DDMMYYYY). The EEE department has no attendance file, so EEE students hear marks only. Students absent for a whole test hear "absent for the test".
- **Faculty cannot be tried by voice yet:** no faculty list is loaded. `erp-lookup/test_api.py` covers the faculty rules with made-up data. Once you have `faculty.csv` and `faculty_classes.csv`, load them with `python load_contacts.py --faculty faculty.csv faculty_classes.csv` (in `erp-lookup`). Never run `load_contacts.py --fake` on the real database; it now refuses unless `ERP_DB` names a copy.
- Three wrong dates of birth on one register number in an hour lock it (it then says it cannot verify right now). To unlock after testing: `python -I -X utf8 -c "import sqlite3; c=sqlite3.connect(r'C:\ACT-Calling-Agent\erp-lookup\erp.db'); c.execute(\"delete from audit where result in ('verification_failed','locked_out')\"); c.commit()"`

## What to try, and what you should see

**Opening.** The greeting plays at once: "Welcome to Agni College of Technology, this is Agni AI. This call may be recorded..." You should hear a very quiet office murmur under the whole call (synthetic; switch it off with `PHONE_BACKGROUND=off` in `.env`).

**Questions** (any caller): courses, fees, hostel, placements, admissions, location. Two or three short sentences, no "bro" or "anna", same facts as the website bot.

**Time.** "Is the college office open now?" It answers from the current India time: office hours are 8 AM to 5 PM, Monday to Saturday.

**Languages.** Ask in Tamil: spoken Tamil back. Say "hostel iruka?": Tanglish back. Switch to English: it follows.

**Interrupting.** Talk over a long answer; it should stop within about a second. Say only "okay" while it talks; it keeps going. (Final tuning waits for the real phone.)

**Records** (any caller number, a student picked as above): "I want to know my marks" -> register number -> date of birth -> it reads the marks (the newest test, "Internal Assessment Test 2") and, if you asked for both, attendance. Wrong date of birth: "could not verify"; three wrong tries: "cannot verify right now". The same flow works on the website: the typed chat and "Let's Talk" ask for the same two details.

**Faculty** (only once a faculty list is loaded, see above): "Which students in my class are below 75 percent attendance?" -> it asks for your faculty ID -> it reads it back letter by letter ("F A C 1 0 0 1, is that right?") -> "yes" -> it lists your classes if you have more than one -> you pick one -> the names below 75%. "Latest internal assessment result for my ECE class" gives the marks summary. A wrong ID: "couldn't verify"; three wrong tries lock the number like a wrong date of birth.

**Leads.** As an unknown caller say you want to join computer science, give a name and a ten-digit number. It reads the number back digit by digit; say "yes". It thanks you and a row appears in the leads Sheet with source `phone`. (On the website chat the same flow saves with source `chat`.) Delete test rows afterwards.

**Transfer.** "Let me talk to someone in admissions." One spoken line, the page log shows a `transfer` message with the number, the call ends. Nothing is dialled on the browser line (real transfer is tested on the real phone).

**Ending.** "Okay thank you, that's all." A short goodbye, then the call closes by itself.

**Quiet caller.** Say nothing after the greeting. About 10 seconds later: "are you still there?"; 10 seconds after that: a goodbye and the call closes.

## After every call

- `C:\ACT-Voice-Assistant\voice-pipeline\logs\<date>\phone-test-<id>\` holds `transcript.json`, `audio.wav` and, a few seconds after the call ends, `call_record.json`. (The folder date is UTC.)
- A new row appears in the `Calls` tab of the calls Sheet. Delete test rows afterwards.
- The phone-agent window prints `[latency]` and `[turn]` lines for each answer.

Report anything that sounds wrong with what you said and what it replied; the transcript file has both.

## Automated checks (optional)

```powershell
cd C:\ACT-Calling-Agent\phone-agent;           .\venv\Scripts\python.exe -m pytest tests -p no:cacheprovider
cd C:\ACT-Voice-Assistant\rag-backend;         .\venv\Scripts\python.exe -m pytest tests -p no:cacheprovider
cd C:\ACT-Voice-Assistant\voice-pipeline;      .\venv\Scripts\python.exe -m pytest tests -p no:cacheprovider
```

Live scripts (need the three services running; they call the real vendors and some write real rows). The records ones use ONE REAL student: by default the first register number of CSE section A, or the one you name with `$env:LIVE_TEST_REG = "<register number>"` (use a student who agrees: the details go to Sarvam and Cartesia and into the call logs; the wrong-date-of-birth dialog locks that student for an hour and only runs with `LIVE_TEST_LOCKOUT=1`; faculty dialogs are skipped until a faculty list is loaded):
`phone-agent\live\records_dialogs.py` (typed callers against the real model; `LIVE_LEAD_TEST=1` also saves a lead),
`phone-agent\live\voice_calls.py <end-call|transfer|quiet|cap|records>` (spoken callers; start the phone agent with `PHONE_BACKGROUND=off` for these).
