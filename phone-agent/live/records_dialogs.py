"""Live check of the phone prompt + tools, with typed turns instead of audio.

Needs rag-backend (RAG_BACKEND_PUBLIC_URL) and erp-lookup (ERP_URL) running. The records dialogs use ONE
REAL student from erp.db: by default the first register number of CSE section A, or the one you name with
LIVE_TEST_REG (see real_student.py: the student's details reach Sarvam and the call logs). It plays scripted callers against the real model, runs the tools the way
the phone agent does, and prints what the bot said and which tools it called. Costs a few Sarvam calls.

    python live/records_dialogs.py            (all dialogs; optionally set $env:LIVE_TEST_REG first)
    python live/records_dialogs.py outbound   (outbound dialogs only; no student data)
    python live/records_dialogs.py faculty    (needs a faculty list in erp.db; none is loaded today)

The dialog that gives three wrong dates of birth LOCKS that student's register number for an hour, so it
only runs with LIVE_TEST_LOCKOUT=1.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: F401,E402
import aiohttp  # noqa: E402
from erp_client import ErpClient  # noqa: E402
from prompts import Lead, admissions_phone, outbound_greeting  # noqa: E402
from tools import OUTBOUND_TOOLS, TOOLS, _compact, caller_words_since_last_lookup, faculty_id_said  # noqa: E402
import real_student  # noqa: E402

OPENAI_TOOLS = [{"type": "function", "function": f.to_default_dict()} for f in TOOLS.standard_tools]
BACKEND = os.environ["RAG_BACKEND_PUBLIC_URL"].rstrip("/")
KEY = os.environ.get("RAG_BACKEND_AUTH_KEY", "")


async def run_tool(erp, number, name, args, messages, state):
    if name == "get_student_report":
        return await erp.student(number, str(args.get("reg_no", "")), str(args.get("date_of_birth", "")),
                                 str(args.get("topic", "both")), str(args.get("subject", "")))
    if name == "get_class_summary":  # same guard and memory as tools.get_class_summary
        fid = _compact(str(args.get("faculty_id", "")))
        if not fid and state.get("fid"):
            fid = state["fid"]
        elif fid != state.get("fid") and not faculty_id_said(type("C", (), {"messages": messages})(), fid):
            return {"status": "need_details", "speech": "Ask the caller for their faculty ID. Do not guess it."}
        ctx = type("C", (), {"messages": messages})()
        class_name = str(args.get("class_name", "")).strip() or caller_words_since_last_lookup(ctx)
        result = await erp.class_summary(number, fid, str(args.get("topic", "")), class_name)
        if result.get("status") in ("ok", "choose_class", "choose_topic"):
            state["fid"] = fid
        return result
    if name == "transfer_call":
        return {"status": "ok", "transfer": await erp.route(str(args.get("department", "reception")))}
    return {"status": "ok"}


async def dialog(http, title, number, turns):
    erp = ErpClient()
    who = await erp.identify(number)
    headers = {"Authorization": f"Bearer {KEY}", "X-Source": "phone", "X-Session-Id": f"live-{title}-{os.getpid()}",
               "X-Caller-Role": who.get("role", "unknown"), "X-Caller-Name": who.get("first_name", "")}
    print(f"\n=== {title}  (caller {number[-4:]}, role {who.get('role')})")
    messages, state = [], {}
    for said in turns:
        print(f"CALLER: {said}")
        messages.append({"role": "user", "content": said})
        for _ in range(3):
            async with http.post(f"{BACKEND}/v1/chat/completions", headers=headers,
                                 json={"model": "agni-ai", "messages": messages, "tools": OPENAI_TOOLS}) as r:
                msg = (await r.json())["choices"][0]["message"]
            if msg.get("content"):
                print(f"BOT:    {msg['content']}")
            calls = msg.get("tool_calls") or []
            messages.append({k: v for k, v in msg.items() if v is not None})
            if not calls:
                break
            for c in calls:
                args = json.loads(c["function"]["arguments"] or "{}")
                shown = {k: ("<hidden>" if k in ("reg_no", "date_of_birth") else v) for k, v in args.items()}
                result = await run_tool(erp, number, c["function"]["name"], args, messages, state)
                print(f"TOOL:   {c['function']['name']}({shown}) -> {json.dumps(result)[:150]}")
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result)})
                if c["function"]["name"] in ("end_call", "transfer_call"):
                    return


async def outbound_dialog(http, title, turns, lead=None):
    """The college calls a lead back: the greeting is already said, the person answers."""
    lead = lead or Lead(name="Ravi", course="B.E. Computer Science", source="our website", date="recently")
    tools_out = [{"type": "function", "function": f.to_default_dict()} for f in OUTBOUND_TOOLS.standard_tools]
    headers = {"Authorization": f"Bearer {KEY}", "X-Source": "phone", "X-Session-Id": f"live-{title}-{os.getpid()}",
               "X-Call-Direction": "outbound", "X-Lead-Name": lead.name, "X-Lead-Course": lead.course,
               "X-Lead-Source": lead.source, "X-Lead-Date": lead.date, "X-Admissions-Phone": admissions_phone()}
    greeting = outbound_greeting(lead)
    print(f"\n=== {title}  (outbound to {lead.name or 'unnamed lead'})\nBOT:    {greeting}")
    messages = [{"role": "assistant", "content": greeting}]
    for said in turns:
        print(f"LEAD:   {said}")
        messages.append({"role": "user", "content": said})
        for _ in range(2):
            async with http.post(f"{BACKEND}/v1/chat/completions", headers=headers,
                                 json={"model": "agni-ai", "messages": messages, "tools": tools_out}) as r:
                msg = (await r.json())["choices"][0]["message"]
            if msg.get("content"):
                print(f"BOT:    {msg['content']}")
            calls = msg.get("tool_calls") or []
            messages.append({k: v for k, v in msg.items() if v is not None})
            if not calls:
                break
            for c in calls:
                print(f"TOOL:   {c['function']['name']}({c['function']['arguments']})")
                if c["function"]["name"] in ("end_call", "transfer_call", "leave_voicemail"):
                    return
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps({"status": "ok"})})


async def outbound_dialogs(http):
    if os.environ.get("OUTBOUND_ONLY"):
        names = os.environ["OUTBOUND_ONLY"].split(",")
        if "visit" in names:
            await outbound_dialog(http, "outbound-visit", [
                "Yes, this is Ravi. Tell me.", "Yes, I am still interested.", "What is the fee for computer science?",
                "Can I visit the campus on Saturday at 11?", "Okay thank you, bye."])
        if "wrong" in names:
            await outbound_dialog(http, "outbound-wrong-number", ["Ravi? No, wrong number."])
        return
    await outbound_dialog(http, "outbound-visit", [
        "Yes, this is Ravi. Tell me.", "Yes, I am still interested.", "What is the fee for computer science?",
        "Can I visit the campus on Saturday at 11?", "Okay thank you, bye."])
    await outbound_dialog(http, "outbound-sunday", [
        "Yes speaking", "I want to visit the campus this Sunday morning"])
    await outbound_dialog(http, "outbound-not-now", ["I am busy now, call me tomorrow evening."])
    await outbound_dialog(http, "outbound-stop", ["Please stop calling me."])
    await outbound_dialog(http, "outbound-voicemail", [
        "The person you are calling is not available. Please leave your message after the tone."])
    await outbound_dialog(http, "outbound-wrong-number", ["Ravi? No, wrong number."])
    await outbound_dialog(http, "outbound-tamil", [
        "ஆமா, நான் ரவி தான் பேசுறேன்.", "ஹாஸ்டல் வசதி இருக்கா?"])
    await outbound_dialog(http, "outbound-person", ["Can I talk to someone from admissions?"])
    await outbound_dialog(http, "outbound-no-name", ["Yes, who is this?"], lead=Lead())


async def faculty_dialogs(http):
    # The old dialogs used made-up faculty (FAC1001, FAC1002) that no longer exist. There is no faculty list
    # in erp.db yet: load one (load_contacts.py --faculty) and write dialogs for those people here.
    if not real_student.faculty_loaded():
        print("\n(faculty dialogs skipped: no faculty are loaded in erp.db; erp-lookup/test_api.py covers the faculty rules)")
        return
    print("\n(faculty are loaded, but this script has no dialogs for them yet: add them for the real faculty IDs)")


async def main():
    async with aiohttp.ClientSession() as http:
        if sys.argv[1:] == ["faculty"]:
            await faculty_dialogs(http)
            return
        if sys.argv[1:] == ["outbound"]:
            await outbound_dialogs(http)
            return
        st = real_student.load()
        await dialog(http, "student-marks", st.caller, [
            "Hi, I want to know my marks", st.reg, st.dob_numeric, "marks"])
        await dialog(http, "tamil-attendance", st.caller, [
            "Tell me my attendance percentage.", f"என்னோட ரெஜிஸ்டர் நம்பர் வந்து {st.reg}.", "ஆமா",
            f"என்னோட டேட் ஆஃப் பர்த் வந்து {st.dob_tamil}."])
        await dialog(http, "parent-attendance", st.caller, [
            "I want to know my daughter's attendance", st.reg, "yes", st.dob_english])
        if os.environ.get("LIVE_TEST_LOCKOUT") == "1":  # three wrong tries LOCK this student for an hour
            await dialog(http, "wrong-dob", st.caller, [
                "Tell me my attendance", st.reg, "first January two thousand", "attendance",
                "12-05-2005", st.reg, "03-03-2003"])
        await dialog(http, "unknown-caller", "9111111111", ["Can you tell me my son's marks?"])
        await faculty_dialogs(http)
        await dialog(http, "transfer", "9111111111", ["I want to talk to someone in admissions about fees"])
        await dialog(http, "office-open-now", "9111111111", ["Is the college office open right now?"])
        # Writes a real row to the leads Sheet (source phone); delete it afterwards.
        if os.environ.get("LIVE_LEAD_TEST") == "1":
            await dialog(http, "lead-phone", "9111111111", [
                "I'm interested in joining computer science", "My name is Local Test Delete and my number is 9876543210",
                "yes that's right"])
        await dialog(http, "wrapping-up", "9111111111", ["What courses do you offer?", "Okay, thank you, that's all."])


asyncio.run(main())
