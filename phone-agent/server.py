"""Phone agent server. Phase 3: the browser test line with records, transfer and call
housekeeping. Vobiz routes arrive in Phase 5."""
import asyncio
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketException
from starlette.requests import HTTPConnection
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response

import admin_accounts
import admin_audit
import admin_auth
import config  # noqa: F401  (loads .env files and the shared voice-pipeline path)
from prompts import GREETING

app = FastAPI(title="Agni AI Phone Agent")
api = APIRouter()  # the dashboard's routes: mounted at /test (dev, switch) and /admin (signed-in staff), see the end

# The test page lets anyone who reaches it start a call that spends vendor credits.
# Switch it off (ENABLE_TEST_PAGE=0) on any server the public can reach.
TEST_PAGE_ENABLED = os.environ.get("ENABLE_TEST_PAGE", "1") == "1"
STATIC = Path(__file__).parent / "static"


def _warm_up():
    """Import what a call imports, and load the turn-taking models, before the first call."""
    import call_control, call_pipeline, erp_client, phone_audio, post_call, tools  # noqa: F401
    import background_sound  # noqa: F401
    import conversation_router, latency_metrics, pipeline, speech_text_filter  # noqa: F401
    import pipecat.processors.audio.audio_buffer_processor  # noqa: F401
    import pipecat.services.cartesia.tts, pipecat.services.openai.llm, pipecat.services.sarvam.stt  # noqa: F401
    import pipecat.transports.websocket.fastapi  # noqa: F401
    from turn_taking import build_user_aggregator_params

    build_user_aggregator_params("en")


@app.on_event("startup")
async def _startup():
    import greeting_cache
    from conversation_logger import prune_old_logs

    prune_old_logs()  # 90-day retention, shared with the website's call logs
    admin_audit.prune()  # the dashboard's audit log: same 90 days
    asyncio.create_task(greeting_cache.ensure_rendered("en", GREETING))
    if TEST_PAGE_ENABLED or admin_auth.enabled():  # campaign calls ring on the dashboard until the Vobiz line exists
        from dialler import dialler

        dialler.start()
    # Load the turn-taking models now: the first call after a restart waited about 4 s for
    # them (2026-10-20, seen in a recording: the greeting began 5 s after the call opened).
    await asyncio.to_thread(_warm_up)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/test")
async def test_page():
    if not TEST_PAGE_ENABLED:
        return JSONResponse({"detail": "disabled"}, status_code=404)
    return FileResponse(STATIC / "test.html")


# Call history for the test page. Under /test so the server's nginx password covers it
# (deploy/nginx/act-agent.conf): transcripts and recordings can hold student records.
@api.get("/api/calls")
async def calls(page: int = 1, per_page: int = 20):
    from call_history import list_calls

    return await asyncio.to_thread(list_calls, page, per_page)


@api.get("/api/calls/{call_id}", dependencies=[Depends(admin_auth.guard("call.view", admin=False))])
async def call_details(call_id: str):
    from call_history import call_detail

    detail = await asyncio.to_thread(call_detail, call_id)
    return detail if detail else JSONResponse({"detail": "not found"}, status_code=404)


@api.get("/api/calls/{call_id}/audio", dependencies=[Depends(admin_auth.guard("recording.play", admin=False))])
async def call_audio(call_id: str):
    from call_history import audio_path

    path = audio_path(call_id)
    if not path:
        return Response(status_code=404)
    return FileResponse(path, media_type="audio/wav", filename=f"{call_id}.wav")


# ---------------------------------------------------------------- outbound campaigns (test page)
def _bad(e: Exception):
    return JSONResponse({"detail": str(e)}, status_code=400)


@api.get("/api/campaigns")
async def campaigns_list():
    import campaigns as C

    return {"campaigns": await asyncio.to_thread(C.list_campaigns)}


@api.post("/api/campaigns", dependencies=[Depends(admin_auth.guard("campaign.create", admin=True))])
async def campaigns_create(spec: dict = Body(...)):
    import campaigns as C

    try:
        return await asyncio.to_thread(C.create_campaign, spec)
    except (ValueError, TypeError) as e:
        return _bad(e)


@api.get("/api/campaigns/{campaign_id}")
async def campaigns_detail(campaign_id: str, status: str = ""):
    import campaigns as C

    camp = await asyncio.to_thread(C.get_campaign, campaign_id)
    if not camp:
        return JSONResponse({"detail": "not found"}, status_code=404)
    camp["calls"] = await asyncio.to_thread(C.campaign_calls, campaign_id, status)
    camp["timeline"] = await asyncio.to_thread(C.campaign_timeline, campaign_id)
    camp["stop_count"] = await asyncio.to_thread(C.stop_count, campaign_id)
    return camp


@api.get("/api/analytics")
async def analytics_report(agent: str = "inbound", date_from: str = "", date_to: str = "", campaign: str = "",
                           language: str = "", role: str = ""):
    """Agent Analytics (all tabs) for the inbound or outbound agent, computed from the saved calls."""
    import analytics

    try:
        return await asyncio.to_thread(analytics.report, agent, date_from or None, date_to or None, campaign, language, role)
    except ValueError as e:
        return _bad(e)


@api.get("/api/sentiment/status")
async def sentiment_status():
    import sentiment

    return sentiment.status()


@api.post("/api/sentiment/update", dependencies=[Depends(admin_auth.guard("sentiment.update", admin=True))])
async def sentiment_update(date_from: str = "", date_to: str = ""):
    """Build the full sentiment report (website and phone) for a range, in the background."""
    from datetime import date, timedelta

    import sentiment

    try:
        end = date.fromisoformat(date_to) if date_to else date.today()
        start = date.fromisoformat(date_from) if date_from else end - timedelta(days=6)
    except ValueError as e:
        return _bad(e)
    if start > end or (end - start).days > 92:
        return _bad(ValueError("Pick a range of at most 3 months."))
    return sentiment.start_update(start, end)  # starts a background task, returns the progress


@api.get("/sentiment-report", dependencies=[Depends(admin_auth.guard("sentiment.report", admin=False))])
async def sentiment_report_page():
    """The newest full report (website chat and voice, phone in and out) as a page."""
    import sentiment

    path = sentiment.latest_report()
    if not path:
        return PlainTextResponse("No sentiment report yet. Use Update on the Analytics page's Sentiment tab.", status_code=404)
    return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-cache"})


@api.get("/api/attempts")
async def attempts(hours: float = 24):
    """Every campaign attempt in the last `hours` (the campaigns list's calls chart)."""
    from datetime import timedelta

    import campaigns as C

    since = C.iso(C.now_utc() - timedelta(hours=max(0.1, min(hours, 24 * 90))))
    rows = await asyncio.to_thread(C.all_attempts, since)
    return {"attempts": [{k: r[k] for k in ("started_at", "result", "campaign_id", "campaign_name")} for r in rows]}


@api.post("/api/campaigns/{campaign_id}/cancel", dependencies=[Depends(admin_auth.guard("campaign.cancel", admin=True))])
async def campaigns_cancel(campaign_id: str):
    import campaigns as C
    from dialler import dialler

    try:
        camp = await asyncio.to_thread(C.cancel_campaign, campaign_id)
    except ValueError as e:
        return _bad(e)
    cur = dialler.current
    if cur and cur["campaign_id"] == campaign_id and cur["state"] == "ringing":
        dialler.finish(cur["attempt_id"], "cancelled", "campaign cancelled")
    return camp


@api.post("/api/campaigns/{campaign_id}/cohorts", dependencies=[Depends(admin_auth.guard("campaign.cohort", admin=True))])
async def campaigns_add_cohort(campaign_id: str, cohort: dict = Body(...)):
    import campaigns as C

    try:
        return await asyncio.to_thread(C.add_cohort, campaign_id, cohort)
    except ValueError as e:
        return _bad(e)


@api.post("/api/campaigns/{campaign_id}/stops", dependencies=[Depends(admin_auth.guard("campaign.stops", admin=True))])
async def campaigns_stops(campaign_id: str, body: dict = Body(...)):
    """A stop file: numbers this campaign must not call (a list, or CSV/plain text, one per line)."""
    import re

    import campaigns as C

    # One number per line (or comma/semicolon separated); spaces inside a number are kept ("98765 43210").
    phones = body.get("phones") or re.split(r"[\r\n,;\t]+", body.get("text") or "")
    return {"added": await asyncio.to_thread(C.stop_add, campaign_id, phones),
            "total": await asyncio.to_thread(C.stop_count, campaign_id)}


@api.post("/api/recipients/parse", dependencies=[Depends(admin_auth.guard("recipients.parse", admin=True))])
async def recipients_parse(body: dict = Body(...)):
    """An uploaded CSV (the page reads the file and sends its text): columns, rows, suggested mapping."""
    import campaigns as C

    parsed = C.parse_csv(body.get("text") or "")
    if not parsed["columns"]:
        return _bad(ValueError("The file has no header row."))
    return parsed


@api.post("/api/recipients/validate", dependencies=[Depends(admin_auth.guard("recipients.validate", admin=True))])
async def recipients_validate(body: dict = Body(...)):
    import campaigns as C

    valid, invalid = C.build_recipients(body.get("rows") or [], body.get("mapping") or {})
    return {"valid": len(valid), "invalid": invalid, "preview": [{**r, "phone": C.mask(r["phone"])} for r in valid[:5]]}


@api.get("/api/recipients/sheet", dependencies=[Depends(admin_auth.guard("recipients.sheet", admin=True))])
async def recipients_sheet():
    import campaigns as C

    try:
        return await asyncio.to_thread(C.leads_sheet_rows)
    except Exception as e:
        return _bad(e)


@api.get("/api/recipients/sample.csv")
async def recipients_sample():
    import campaigns as C

    return PlainTextResponse(C.sample_csv(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=outbound_sample.csv"})


@api.get("/api/dnd")
async def dnd_list():
    import campaigns as C

    return {"dnd": await asyncio.to_thread(C.dnd_list)}


@api.post("/api/dnd", dependencies=[Depends(admin_auth.guard("dnd.add", admin=True))])
async def dnd_add(body: dict = Body(...)):
    import campaigns as C

    ok = await asyncio.to_thread(C.dnd_add, body.get("phone") or "", body.get("reason") or "", "manual")
    return {"ok": True} if ok else _bad(ValueError("Not a valid 10-digit mobile number."))


@api.delete("/api/dnd/{phone}", dependencies=[Depends(admin_auth.guard("dnd.remove", admin=True))])
async def dnd_remove(phone: str):
    import campaigns as C

    return {"removed": await asyncio.to_thread(C.dnd_remove, phone)}


@api.get("/api/ringing")
async def ringing():
    """Polled by the test page: an incoming campaign call to answer, if any (also tells the dialler a page is open)."""
    from dialler import dialler

    return {"ringing": dialler.ringing(), **dialler.status()}


@api.post("/api/ringing/{attempt_id}/decline", dependencies=[Depends(admin_auth.guard("ringing.decline", admin=True))])
async def ringing_decline(attempt_id: str):
    from dialler import dialler

    return {"declined": dialler.decline(attempt_id)}


_PAGE_FILES = {"campaigns.js": "application/javascript", "campaigns.css": "text/css",
               "analytics.js": "application/javascript", "analytics.css": "text/css",
               "admin.js": "application/javascript", "admin.css": "text/css"}


@api.get("/static/{name}")
async def page_static(name: str, request: Request):
    """The dashboard's own script and styles (a fixed list: nothing else in the folder is served).
    The page was written for /test; served under /admin the paths inside are changed to /admin."""
    if name not in _PAGE_FILES:
        return Response(status_code=404)
    if request.url.path.startswith("/admin"):
        text = (STATIC / name).read_text(encoding="utf-8").replace("/test/", "/admin/")
        return Response(text, media_type=_PAGE_FILES[name], headers={"Cache-Control": "no-store"})
    return FileResponse(STATIC / name, media_type=_PAGE_FILES[name], headers={"Cache-Control": "no-cache"})


@api.websocket("/ws", dependencies=[Depends(admin_auth.guard("test_call", admin=True))])
async def phone_ws(websocket: WebSocket):
    await websocket.accept()
    from pipecat.pipeline.runner import PipelineRunner

    from call_history import write_meta
    from call_pipeline import start_phone_call
    from phone_audio import BrowserPhoneSerializer
    from post_call import record_call

    from loguru import logger

    from prompts import Lead

    q = websocket.query_params
    lead, campaign = None, None
    attempt_id = q.get("attempt") or ""
    if attempt_id:  # the page answered a ringing campaign call
        from dialler import dialler

        info = dialler.answer(attempt_id)
        if not info:
            await websocket.close(code=4404)  # that call is no longer ringing
            return
        lead = Lead(name=info["lead_name"], course=info["lead_course"], source=info["enquiry_source"],
                    date=info["enquiry_date"], phone=info["phone"])
        campaign = {"id": info["campaign_id"], "name": info["campaign_name"], "attempt_id": attempt_id}
    elif q.get("direction") == "outbound":  # the page plays a lead the college is calling back
        clip = lambda k, n=60: (q.get(k) or "").strip()[:n]
        lead = Lead(name=clip("lead_name", 40), course=clip("lead_course"), source=clip("enquiry_source"),
                    date=clip("enquiry_date", 20), phone=clip("caller", 15))
    session_id = f"phone-test-{uuid.uuid4().hex}"
    started = asyncio.get_running_loop().time()
    try:
        call = await start_phone_call(
            websocket, session_id, BrowserPhoneSerializer(), lead.phone if campaign else q.get("caller", ""),
            live_view=True, lead=lead
        )
    except Exception as e:
        logger.exception("[call] could not start")
        if campaign:
            dialler.call_finished(attempt_id, session_id, 0, error=f"could not start the call: {e}")
        await websocket.close(code=1011)
        return
    try:
        await PipelineRunner().run(call.worker)
    finally:
        if campaign:
            dialler.call_finished(attempt_id, session_id, asyncio.get_running_loop().time() - started)
        try:
            write_meta(session_id, started_at=call.started_at, caller_number=call.caller_number, role=call.role,
                       ended_by=call.control.ended_by, transfer_to=call.control.transfer_to,
                       response_times=call.live.response_times if call.live else None,
                       user_turns=call.live.user_turns if call.live else 0,
                       direction=call.direction, lead=call.lead,
                       language_changes=call.live.language_changes if call.live else None,
                       campaign=campaign, tool_runs=call.live.tool_runs if call.live else None)
        except Exception:
            logger.exception("[call-meta] failed")

        # After the call: structured record + Sheet row. Runs on its own so a slow
        # extraction never holds the connection open. A campaign call's outcome then goes
        # back to the campaign (and "do not call" to the DND list).
        async def after_call():
            record = await record_call(
                session_id, call.role, call.caller_number, call.control.ended_by, call.control.transfer_to,
                direction=call.direction, lead=call.lead)
            if campaign:
                dialler.record_outcome(attempt_id, record)
            # Then the sentiment judgement for the Analytics page (same script as the website report).
            import sentiment
            from call_history import call_dir
            await sentiment.analyse_call(call_dir(session_id))

        asyncio.create_task(after_call())


# ---------------------------------------------------------------- website bot data (admin dashboard)
@api.get("/api/conversations")
async def conversations(kind: str = "voice", page: int = 1, per_page: int = 20, language: str = ""):
    """The website bot's voice calls (kind=voice) or typed chats (kind=chat), newest first."""
    import admin_data

    try:
        return await asyncio.to_thread(admin_data.list_conversations, kind, page, per_page, language)
    except ValueError as e:
        return _bad(e)


@api.get("/api/leads", dependencies=[Depends(admin_auth.guard("leads.view"))])
async def leads(page: int = 1, per_page: int = 50, q: str = ""):
    import admin_data

    return await asyncio.to_thread(admin_data.list_leads, page, per_page, q)


@api.get("/api/leads.csv", dependencies=[Depends(admin_auth.guard("leads.export"))])
async def leads_export():
    import admin_data

    return PlainTextResponse(await asyncio.to_thread(admin_data.leads_csv), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=leads.csv"})


@api.get("/api/audit", dependencies=[Depends(admin_auth.guard("audit.view", admin=True))])
async def audit(page: int = 1, per_page: int = 50, email: str = "", action: str = ""):
    return await asyncio.to_thread(admin_audit.list_entries, page, per_page, email, action)


# ---------------------------------------------------------------- staff accounts (administrators only)
def _everyone() -> list[dict]:
    """Everyone with access: password accounts plus people on the server's Google list."""
    rows = [{"email": a["email"], "role": a["role"], "source": "account", "disabled": bool(a["disabled"]),
             "locked": a["locked"], "must_change": bool(a["must_change"]), "last_login": a["last_login"]}
            for a in admin_accounts.list_all()]
    have = {r["email"] for r in rows}
    for email, role in sorted(admin_auth.allowed().items()):
        if email not in have:
            rows.append({"email": email, "role": role, "source": "google list", "disabled": False, "locked": False,
                         "must_change": False, "last_login": ""})
    return rows


def _would_leave_no_admin(email: str) -> bool:
    """True if taking this person's access away (disable, delete) would leave no active administrator."""
    email = email.lower()
    others = [r for r in _everyone() if r["email"] != email and r["role"] == "admin" and not r["disabled"]]
    return not others


@api.get("/api/staff", dependencies=[Depends(admin_auth.guard("staff.view", admin=True))])
async def staff_list():
    return {"staff": await asyncio.to_thread(_everyone), "google": admin_auth.google_enabled()}


@api.post("/api/staff", dependencies=[Depends(admin_auth.guard("staff.create", admin=True))])
async def staff_create(request: Request, body: dict = Body(...)):
    try:
        await asyncio.to_thread(admin_accounts.create, str(body.get("email") or ""), str(body.get("role") or "staff"),
                                str(body.get("password") or ""), request.state.user["email"], True)
    except ValueError as e:
        return _bad(e)
    return {"ok": True}


@api.post("/api/staff/{email}/password", dependencies=[Depends(admin_auth.guard("staff.reset_password", admin=True))])
async def staff_reset(email: str, body: dict = Body(...)):
    """A new first password for someone; they must change it when they next sign in."""
    try:
        await asyncio.to_thread(admin_accounts.set_password, email, str(body.get("password") or ""), True)
    except ValueError as e:
        return _bad(e)
    return {"ok": True}


@api.post("/api/staff/{email}/disabled", dependencies=[Depends(admin_auth.guard("staff.disable", admin=True))])
async def staff_disable(email: str, body: dict = Body(...)):
    disabled = bool(body.get("disabled"))
    if disabled and _would_leave_no_admin(email):
        return _bad(ValueError("That would leave no active administrator."))
    try:
        await asyncio.to_thread(admin_accounts.set_disabled, email, disabled)
    except ValueError as e:
        return _bad(e)
    return {"ok": True}


@api.delete("/api/staff/{email}", dependencies=[Depends(admin_auth.guard("staff.delete", admin=True))])
async def staff_delete(email: str):
    if _would_leave_no_admin(email):
        return _bad(ValueError("That would leave no active administrator."))
    try:
        await asyncio.to_thread(admin_accounts.delete, email)
    except ValueError as e:
        return _bad(e)
    return {"ok": True}


# ---------------------------------------------------------------- the dashboard at /admin
# Sign-in: admin_auth.py. Everything under /admin except the page itself and the login calls below
# needs a signed-in person (router dependency), and the old /test paths stay as before.
_NOT_SET_UP = """<!doctype html><meta charset="utf-8"><title>Agni AI admin</title>
<body style="font:16px system-ui;max-width:34rem;margin:15vh auto;padding:0 1rem">
<h1>Admin sign-in is not set up</h1>
<p>Set GOOGLE_CLIENT_ID, ADMIN_SESSION_SECRET (32+ characters) and ADMIN_ALLOWED_EMAILS on the server, then restart.</p>"""


@app.middleware("http")
async def admin_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/admin")
@app.get("/admin/")
async def admin_page(request: Request):
    if not admin_auth.enabled():
        return HTMLResponse(_NOT_SET_UP, status_code=503)
    if not admin_auth.current_user(request):
        page = (STATIC / "admin_login.html").read_text(encoding="utf-8")
        return HTMLResponse(page.replace("__GOOGLE_CLIENT_ID__", admin_auth.client_id()))  # empty: no Google button
    page = (STATIC / "test.html").read_text(encoding="utf-8").replace("/test/", "/admin/")
    page = page.replace("</body>", '<link rel="stylesheet" href="/admin/static/admin.css">'
                                   '<script src="/admin/static/admin.js"></script></body>')
    return HTMLResponse(page)


@app.post("/admin/api/login")
async def admin_login(request: Request, body: dict = Body(...)):
    if not admin_auth.enabled():
        return JSONResponse({"detail": "sign-in is not set up"}, status_code=503)
    try:
        admin_auth.check_origin(request)
        token, user = await admin_auth.login(str(body.get("credential") or ""), admin_auth.client_address(request))
    except admin_auth.AuthError as e:
        return JSONResponse({"detail": str(e)}, status_code=403)
    except Exception as e:  # the cross-site refusal
        return JSONResponse({"detail": getattr(e, "detail", "refused")}, status_code=getattr(e, "status_code", 400))
    response = JSONResponse({"user": user})
    response.set_cookie(admin_auth.COOKIE, token, max_age=int(admin_auth.session_hours() * 3600), httponly=True,
                        secure=admin_auth.is_https(request), samesite="strict", path="/admin")
    return response


@app.post("/admin/api/login-password")
async def admin_login_password(request: Request, body: dict = Body(...)):
    if not admin_auth.enabled():
        return JSONResponse({"detail": "sign-in is not set up"}, status_code=503)
    try:
        admin_auth.check_origin(request)
        token, user = await admin_auth.login_password(str(body.get("email") or ""), str(body.get("password") or ""),
                                                      admin_auth.client_address(request))
    except admin_auth.AuthError as e:
        return JSONResponse({"detail": str(e)}, status_code=403)
    except Exception as e:  # the cross-site refusal
        return JSONResponse({"detail": getattr(e, "detail", "refused")}, status_code=getattr(e, "status_code", 400))
    response = JSONResponse({"user": user})
    response.set_cookie(admin_auth.COOKIE, token, max_age=int(admin_auth.session_hours() * 3600), httponly=True,
                        secure=admin_auth.is_https(request), samesite="strict", path="/admin")
    return response


@app.post("/admin/api/password")
async def admin_change_password(request: Request, body: dict = Body(...)):
    """Someone changes their own password (their current one is checked first)."""
    user = admin_auth.current_user(request)
    if not user:
        return JSONResponse({"detail": "sign in required"}, status_code=401)
    try:
        admin_auth.check_origin(request)
    except Exception as e:
        return JSONResponse({"detail": getattr(e, "detail", "refused")}, status_code=getattr(e, "status_code", 400))
    if not user["has_password"]:
        return _bad(ValueError("This account signs in with Google; it has no password to change."))
    ip = admin_auth.client_address(request)
    if not await asyncio.to_thread(admin_accounts.check_login, user["email"], str(body.get("current") or "")):
        admin_audit.log(user["email"], "password_change_failed", detail="wrong current password", ip=ip)
        return _bad(ValueError("The current password is wrong."))
    try:
        await asyncio.to_thread(admin_accounts.set_password, user["email"], str(body.get("new") or ""), False)
    except ValueError as e:
        return _bad(e)
    admin_audit.log(user["email"], "password_change", ip=ip)
    return {"ok": True}


@app.post("/admin/api/logout")
async def admin_logout(request: Request):
    user = admin_auth.current_user(request)
    if user:
        admin_audit.log(user["email"], "logout", ip=admin_auth.client_address(request))
    response = JSONResponse({"ok": True})
    response.delete_cookie(admin_auth.COOKIE, path="/admin")
    return response


@app.get("/admin/api/me")
async def admin_me(request: Request):
    user = admin_auth.current_user(request)
    return user if user else JSONResponse({"detail": "sign in required"}, status_code=401)


def _dev_page_only(conn: HTTPConnection) -> None:
    """The old /test paths exist only while the test page is switched on (ENABLE_TEST_PAGE)."""
    if not TEST_PAGE_ENABLED:
        if conn.scope["type"] == "websocket":
            raise WebSocketException(code=4403)
        raise HTTPException(404, "disabled")


app.include_router(api, prefix="/test", dependencies=[Depends(_dev_page_only)])
app.include_router(api, prefix="/admin", dependencies=[Depends(admin_auth.staff_only)])
