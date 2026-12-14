"""The admin dashboard: Google sign-in, the allow-list, roles, the audit log, the website panels and
leads. Google itself is replaced by a stub (a real sign-in needs a browser and a real client id); the
session cookie, the allow-list, the role checks and every route are the real ones."""
import json
import os
import sqlite3
import sys
import wave
from pathlib import Path

import pytest

os.environ.setdefault("SARVAM_API_KEY", "t")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402  (first: config.py puts voice-pipeline, which has its own server.py, ahead on the path)
import admin_audit  # noqa: E402
import admin_auth as A  # noqa: E402
import call_history as H  # noqa: E402
import campaigns as C  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

STAFF = "teacher@gmail.com"
ADMIN = "boss@gmail.com"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-123")
    monkeypatch.setenv("ADMIN_SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("ADMIN_ALLOWED_EMAILS", f"{ADMIN}:admin, {STAFF}")
    monkeypatch.setenv("ADMIN_DB", str(tmp_path / "admin.db"))
    monkeypatch.setenv("LEADS_DB", str(tmp_path / "leads.db"))
    monkeypatch.setattr(C, "DB_PATH", tmp_path / "campaigns.db")
    monkeypatch.setattr(H, "LOGS_DIR", tmp_path / "voice-logs")
    monkeypatch.setattr(H, "CHAT_LOGS_DIR", tmp_path / "chat-logs")
    A._attempts.clear()

    def google(credential):                       # stands in for Google's token check
        if credential.startswith("good:"):
            return {"email": credential[5:], "email_verified": True}
        if credential.startswith("unverified:"):
            return {"email": credential[11:], "email_verified": False}
        raise ValueError("bad token")
    monkeypatch.setattr(A, "_verify_google", google)
    return tmp_path


def client(world) -> TestClient:
    return TestClient(server.app)


def sign_in(c: TestClient, email: str):
    r = c.post("/admin/api/login", json={"credential": f"good:{email}"})
    assert r.status_code == 200, r.text
    return r


def audit_actions() -> list[str]:
    return [(e["email"], e["action"]) for e in admin_audit.list_entries(1, 200)["entries"]]


# ---------------------------------------------------------------- sign-in
def test_not_set_up_says_so(world, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    r = client(world).get("/admin")
    assert r.status_code == 503 and "not set up" in r.text


def test_signed_out_visitor_gets_the_login_page_and_no_data(world):
    c = client(world)
    page = c.get("/admin")
    assert page.status_code == 200 and "client-123" in page.text and "Sign in" in page.text
    for path in ("/admin/api/calls", "/admin/api/leads", "/admin/api/conversations", "/admin/api/audit",
                 "/admin/api/calls/abcd1234/audio", "/admin/static/admin.js"):
        assert c.get(path).status_code == 401, path


def test_allowed_account_signs_in_and_gets_the_dashboard(world):
    c = client(world)
    r = sign_in(c, STAFF)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/admin" in cookie
    page = c.get("/admin")
    assert "/admin/static/admin.js" in page.text and "/test/" not in page.text      # paths rewritten
    assert c.get("/admin/api/me").json() == {"email": STAFF, "role": "staff", "must_change": False, "has_password": False}
    assert (STAFF, "login") in audit_actions()


def test_account_not_on_the_list_is_refused_and_logged(world):
    c = client(world)
    r = c.post("/admin/api/login", json={"credential": "good:stranger@gmail.com"})
    assert r.status_code == 403
    assert c.get("/admin/api/me").status_code == 401
    assert ("stranger@gmail.com", "login_denied") in audit_actions()


def test_bad_or_unverified_google_token_is_refused(world):
    c = client(world)
    assert c.post("/admin/api/login", json={"credential": "junk"}).status_code == 403
    assert c.post("/admin/api/login", json={"credential": f"unverified:{STAFF}"}).status_code == 403
    assert c.get("/admin/api/me").status_code == 401


def test_too_many_login_attempts_are_blocked(world):
    c = client(world)
    for _ in range(A.LOGIN_ATTEMPTS):
        c.post("/admin/api/login", json={"credential": "junk"})
    r = c.post("/admin/api/login", json={"credential": f"good:{STAFF}"})
    assert r.status_code == 403 and "Too many" in r.json()["detail"]


def test_tampered_or_expired_session_is_refused(world):
    token = A.make_token(STAFF)
    assert A.read_token(token) == STAFF
    body, sig = token.split(".")
    assert A.read_token(body + "." + sig[:-2] + "AA") is None
    assert A.read_token(A.make_token(STAFF, now=1.0)) is None                     # long expired
    c = client(world)
    c.cookies.set("agni_admin", body + ".forged", path="/admin")
    assert c.get("/admin/api/me").status_code == 401


def test_removing_someone_from_the_list_signs_them_out_at_once(world, monkeypatch):
    c = client(world)
    sign_in(c, STAFF)
    assert c.get("/admin/api/me").status_code == 200
    monkeypatch.setenv("ADMIN_ALLOWED_EMAILS", ADMIN + ":admin")
    assert c.get("/admin/api/me").status_code == 401
    assert c.get("/admin/api/calls").status_code == 401


def test_sign_out_clears_the_session_and_is_logged(world):
    c = client(world)
    sign_in(c, STAFF)
    c.post("/admin/api/logout")
    assert c.get("/admin/api/me").status_code == 401
    assert (STAFF, "logout") in audit_actions()


def test_cross_site_post_is_refused(world):
    c = client(world)
    sign_in(c, ADMIN)
    r = c.post("/admin/api/dnd", json={"phone": "9876543210"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/admin/api/dnd", json={"phone": "9876543210"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200


# ---------------------------------------------------------------- roles
def test_staff_can_look_but_not_change(world):
    c = client(world)
    sign_in(c, STAFF)
    for path in ("/admin/api/calls", "/admin/api/campaigns", "/admin/api/dnd", "/admin/api/analytics",
                 "/admin/api/conversations?kind=chat", "/admin/api/leads"):
        assert c.get(path).status_code == 200, path
    assert c.post("/admin/api/dnd", json={"phone": "9876543210"}).status_code == 403
    assert c.post("/admin/api/campaigns", json={}).status_code == 403
    assert c.post("/admin/api/sentiment/update").status_code == 403
    assert c.get("/admin/api/audit").status_code == 403
    assert (STAFF, "refused") in audit_actions()
    assert c.get("/admin/api/dnd").json()["dnd"] == []                           # nothing was added


def test_admin_can_change_and_read_the_audit_log(world):
    c = client(world)
    sign_in(c, ADMIN)
    assert c.post("/admin/api/dnd", json={"phone": "9876543210", "reason": "asked"}).status_code == 200
    assert c.get("/admin/api/dnd").json()["dnd"]
    log = c.get("/admin/api/audit").json()
    assert (ADMIN, "dnd.add") in [(e["email"], e["action"]) for e in log["entries"]]


def test_the_browser_test_call_is_admins_only(world):
    c = client(world)
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/admin/ws"):
            pass
    assert e.value.code == 4401                                                   # not signed in
    sign_in(c, STAFF)
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/admin/ws"):
            pass
    assert e.value.code == 4403                                                   # staff


# ---------------------------------------------------------------- the old /test paths
def test_old_test_paths_still_work_without_sign_in_when_switched_on(world, monkeypatch):
    c = client(world)
    assert c.get("/test/api/dnd").status_code == 200
    assert c.get("/test/static/campaigns.js").status_code == 200
    monkeypatch.setattr(server, "TEST_PAGE_ENABLED", False)
    assert c.get("/test/api/dnd").status_code == 404
    assert c.get("/test/static/campaigns.js").status_code == 404


# ---------------------------------------------------------------- recordings, conversations, leads
def _wav(path: Path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\x00\x00" * 8000)


def _conversation(folder: Path, first: str, language="en", audio=False):
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(json.dumps({
        "language": language, "logged_at": "2026-12-14T10:00:00+00:00",
        "messages": [{"role": "user", "content": first}, {"role": "assistant", "content": "Sure!"}]}),
        encoding="utf-8")
    if audio:
        _wav(folder / "audio.wav")


def test_website_conversations_are_listed_by_kind(world):
    _conversation(world / "voice-logs" / "2026-12-14" / ("a" * 32), "Tell me about CSE", audio=True)
    _conversation(world / "voice-logs" / "2026-12-14" / "phone-test-abc123", "a phone call")
    _conversation(world / "chat-logs" / "2026-12-14" / "chat-xyz789", "என்ன படிப்புகள்?", language="ta")
    c = client(world)
    sign_in(c, STAFF)
    voice = c.get("/admin/api/conversations?kind=voice").json()
    assert [r["first_question"] for r in voice["conversations"]] == ["Tell me about CSE"]     # no phone call
    assert voice["conversations"][0]["has_audio"] is True
    chat = c.get("/admin/api/conversations?kind=chat").json()
    assert chat["total"] == 1 and chat["conversations"][0]["language"] == "ta"
    assert c.get("/admin/api/conversations?kind=bogus").status_code == 400


def test_opening_and_playing_are_audited_and_paths_cannot_escape(world):
    cid = "b" * 32
    _conversation(world / "voice-logs" / "2026-12-14" / cid, "fees?", audio=True)
    c = client(world)
    sign_in(c, STAFF)
    d = c.get(f"/admin/api/calls/{cid}")
    assert d.status_code == 200 and d.json()["channel"] == "website voice"
    assert c.get(f"/admin/api/calls/{cid}/audio").status_code == 200
    seen = audit_actions()
    assert (STAFF, "call.view") in seen and (STAFF, "recording.play") in seen
    for evil in ("..%2f..%2fadmin", "%2e%2e", "a/b"):
        assert c.get(f"/admin/api/calls/{evil}").status_code == 404, evil


def _leads_db(path: Path):
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ist TEXT, name TEXT, phone TEXT,
                   email TEXT, preferred_course TEXT, language TEXT, source TEXT, in_sheet INTEGER NOT NULL DEFAULT 0)""")
    con.executemany("INSERT INTO leads (ts_ist,name,phone,email,preferred_course,language,source,in_sheet) VALUES (?,?,?,?,?,?,?,?)",
                    [("2026-12-14 10:00:00", "Ravi", "9876543210", "", "B.E. CSE", "en", "chat", 1),
                     ("2026-12-14 11:00:00", "Priya", "9123456780", "p@x.in", "B.Tech IT", "ta", "voice", 0)])
    con.commit(); con.close()


def test_leads_are_listed_searched_and_exported_with_an_audit_trail(world):
    _leads_db(world / "leads.db")
    c = client(world)
    sign_in(c, STAFF)
    d = c.get("/admin/api/leads").json()
    assert d["total"] == 2 and d["leads"][0]["name"] == "Priya"                    # newest first
    assert c.get("/admin/api/leads?q=Ravi").json()["total"] == 1
    csv = c.get("/admin/api/leads.csv")
    assert csv.status_code == 200 and "9876543210" in csv.text and csv.text.startswith("id,")
    assert (STAFF, "leads.view") in audit_actions() and (STAFF, "leads.export") in audit_actions()


def test_no_leads_database_yet_is_an_empty_list_not_an_error(world):
    c = client(world)
    sign_in(c, STAFF)
    assert c.get("/admin/api/leads").json()["total"] == 0


def test_audit_log_keeps_ninety_days(world):
    admin_audit.log("old@x.in", "login")
    con = sqlite3.connect(os.environ["ADMIN_DB"])
    con.execute("UPDATE audit SET ts = '2020-01-01T00:00:00+00:00'"); con.commit(); con.close()
    admin_audit.log("new@x.in", "login")
    assert admin_audit.prune() == 1
    assert [e["email"] for e in admin_audit.list_entries()["entries"]] == ["new@x.in"]


# ---------------------------------------------------------------- email and password accounts
import admin_accounts as ACC  # noqa: E402

PW = "correct horse battery"


def password_in(c: TestClient, email: str, password: str):
    return c.post("/admin/api/login-password", json={"email": email, "password": password})


def test_passwords_are_salted_hashes_and_must_be_strong():
    one, two = ACC.hash_password(PW), ACC.hash_password(PW)
    assert one != two and PW not in one                                   # salted, not stored as typed
    assert ACC.verify_password(PW, one) and not ACC.verify_password(PW + "x", one)
    for weak in ("short", "aaaaaaaaaaaa", "x@y.in"):
        with pytest.raises(ValueError):
            ACC.check_strength(weak, "x@y.in")


def test_password_sign_in_works_and_is_audited(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    c = client(world)
    r = password_in(c, "Clerk@College.in", PW)                            # the email's case does not matter
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert c.get("/admin/api/me").json()["email"] == "clerk@college.in"
    assert c.get("/admin/api/leads").status_code == 200
    assert ("clerk@college.in", "login") in audit_actions()
    # the password is nowhere on disk in the clear
    assert PW.encode() not in Path(os.environ["ADMIN_DB"]).read_bytes()


def test_wrong_password_and_unknown_email_look_the_same(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    c = client(world)
    wrong = password_in(c, "clerk@college.in", "not the password")
    unknown = password_in(c, "nobody@college.in", PW)
    assert wrong.status_code == unknown.status_code == 403
    assert wrong.json() == unknown.json()
    assert c.get("/admin/api/me").status_code == 401
    assert ("nobody@college.in", "login_failed") in audit_actions()


def test_account_locks_after_five_wrong_passwords(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    c = client(world)
    for i in range(ACC.MAX_FAILURES):
        A._attempts.clear()                                               # isolate this from the per-address limit
        password_in(c, "clerk@college.in", f"wrong password {i}")
    A._attempts.clear()
    assert password_in(c, "clerk@college.in", PW).status_code == 403      # locked, even with the right password
    assert [a["locked"] for a in ACC.list_all()] == [True]
    ACC.set_password("clerk@college.in", PW, False)                       # an administrator's reset unlocks it
    assert password_in(c, "clerk@college.in", PW).status_code == 200


def test_password_sign_in_is_limited_per_address(world):
    c = client(world)
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    for _ in range(A.LOGIN_ATTEMPTS):
        password_in(c, "nobody@college.in", "whatever it is")
    r = password_in(c, "clerk@college.in", PW)
    assert r.status_code == 403 and "Too many" in r.json()["detail"]


def test_cross_site_password_login_is_refused(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    r = client(world).post("/admin/api/login-password", json={"email": "clerk@college.in", "password": PW},
                           headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_admin_adds_a_person_who_must_choose_their_own_password(world):
    boss = client(world)
    sign_in(boss, ADMIN)
    assert boss.post("/admin/api/staff", json={"email": "new@college.in", "role": "staff", "password": "weak"}).status_code == 400
    assert boss.post("/admin/api/staff", json={"email": "new@college.in", "role": "staff", "password": "first password 1"}).status_code == 200
    assert boss.post("/admin/api/staff", json={"email": "new@college.in", "role": "staff", "password": "first password 1"}).status_code == 400  # twice

    new = client(world)
    assert password_in(new, "new@college.in", "first password 1").status_code == 200
    assert new.get("/admin/api/me").json()["must_change"] is True
    r = new.get("/admin/api/leads")
    assert r.status_code == 403 and "change your password" in r.json()["detail"]      # nothing opens yet
    assert new.get("/admin/static/admin.js").status_code == 200                       # but the page can show the form

    bad = new.post("/admin/api/password", json={"current": "wrong", "new": "my own long password"})
    assert bad.status_code == 400
    assert new.post("/admin/api/password", json={"current": "first password 1", "new": "short"}).status_code == 400
    assert new.post("/admin/api/password", json={"current": "first password 1", "new": "my own long password"}).status_code == 200
    assert new.get("/admin/api/me").json()["must_change"] is False
    assert new.get("/admin/api/leads").status_code == 200
    assert password_in(client(world), "new@college.in", "first password 1").status_code == 403   # the old one is dead
    seen = audit_actions()
    assert (ADMIN, "staff.create") in seen and ("new@college.in", "password_change") in seen


def test_only_administrators_manage_accounts(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    c = client(world)
    password_in(c, "clerk@college.in", PW)
    assert c.get("/admin/api/staff").status_code == 403
    assert c.post("/admin/api/staff", json={"email": "x@y.in", "role": "admin", "password": "some long password"}).status_code == 403
    assert c.post("/admin/api/staff/clerk@college.in/disabled", json={"disabled": True}).status_code == 403
    assert len(ACC.list_all()) == 1


def test_reset_disable_and_delete(world):
    ACC.create("clerk@college.in", "staff", PW, must_change=False)
    clerk = client(world)
    password_in(clerk, "clerk@college.in", PW)
    boss = client(world)
    sign_in(boss, ADMIN)
    everyone = boss.get("/admin/api/staff").json()["staff"]
    assert {(p["email"], p["source"]) for p in everyone} == {("clerk@college.in", "account"), (ADMIN, "google list"), (STAFF, "google list")}

    assert boss.post("/admin/api/staff/clerk@college.in/password", json={"password": "reset password 99"}).status_code == 200
    assert password_in(client(world), "clerk@college.in", PW).status_code == 403
    assert ACC.get("clerk@college.in")["must_change"] == 1

    assert boss.post("/admin/api/staff/clerk@college.in/disabled", json={"disabled": True}).status_code == 200
    assert clerk.get("/admin/api/me").status_code == 401                  # an open session ends at once
    assert password_in(client(world), "clerk@college.in", "reset password 99").status_code == 403
    assert boss.post("/admin/api/staff/clerk@college.in/disabled", json={"disabled": False}).status_code == 200
    assert boss.delete("/admin/api/staff/clerk@college.in").status_code == 200
    assert ACC.get("clerk@college.in") is None
    assert boss.delete("/admin/api/staff/clerk@college.in").status_code == 400


def test_the_last_administrator_cannot_be_removed(world, monkeypatch):
    monkeypatch.setenv("ADMIN_ALLOWED_EMAILS", STAFF)                     # no Google administrators
    ACC.create("only@college.in", "admin", PW, must_change=False)
    c = client(world)
    password_in(c, "only@college.in", PW)
    assert c.post("/admin/api/staff/only@college.in/disabled", json={"disabled": True}).status_code == 400
    assert c.delete("/admin/api/staff/only@college.in").status_code == 400
    assert ACC.role_of("only@college.in") == "admin"


def test_google_only_people_have_no_password_to_change(world):
    c = client(world)
    sign_in(c, STAFF)
    r = c.post("/admin/api/password", json={"current": "x", "new": "some long password"})
    assert r.status_code == 400 and "Google" in r.json()["detail"]


def test_dashboard_works_with_passwords_only_no_google(world, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    monkeypatch.delenv("ADMIN_ALLOWED_EMAILS")
    c = client(world)
    assert c.get("/admin").status_code == 503                              # nobody can sign in yet
    ACC.create("first@college.in", "admin", PW, must_change=False)
    page = c.get("/admin")
    assert page.status_code == 200 and "CLIENT_ID = ''" in page.text       # no Google button without a client id
    assert password_in(c, "first@college.in", PW).status_code == 200
    assert c.post("/admin/api/login", json={"credential": "good:first@college.in"}).status_code == 403   # Google is off


def test_google_sign_in_also_works_for_a_password_account_holder(world):
    ACC.create("both@gmail.com", "staff", PW, must_change=False)
    c = client(world)
    sign_in(c, "both@gmail.com")
    assert c.get("/admin/api/me").json()["role"] == "staff"
