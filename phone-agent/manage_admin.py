"""Manage dashboard accounts from the server's command line.

The first administrator has to be made here, because nobody can sign in yet to make one on the page.
After that, administrators add and manage people in the dashboard's Staff tab.

    python manage_admin.py add you@example.com            # asks for the password; makes an administrator
    python manage_admin.py add teacher@example.com --staff
    python manage_admin.py list
    python manage_admin.py passwd you@example.com         # sets a new password (no forced change)
    python manage_admin.py disable you@example.com        # or: enable

The password is typed at the prompt, never on the command line, so it stays out of the shell history.
Run it from the phone-agent folder with the phone agent's Python (venv), on the machine that holds data/admin.db.
"""
import argparse
import getpass
import sys

import config  # noqa: F401  (loads the .env, so ADMIN_DB is honoured)
import admin_accounts as A


def _ask_password(email: str) -> str:
    first = getpass.getpass(f"Password for {email} (at least {A.MIN_PASSWORD} characters): ")
    if first != getpass.getpass("Again: "):
        sys.exit("The two passwords are different. Nothing was changed.")
    return first


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add"); add.add_argument("email"); add.add_argument("--staff", action="store_true")
    sub.add_parser("list")
    for name in ("passwd", "disable", "enable"):
        sub.add_parser(name).add_argument("email")
    a = ap.parse_args()
    try:
        if a.cmd == "add":
            A.create(a.email, "staff" if a.staff else "admin", _ask_password(a.email), by="command line", must_change=False)
            print(f"Created {'staff' if a.staff else 'administrator'} account for {a.email.lower()}.")
        elif a.cmd == "list":
            for r in A.list_all():
                status = "disabled" if r["disabled"] else "locked" if r["locked"] else "active"
                print(f"{r['email']:40} {r['role']:6} {status:9} last sign-in: {r['last_login'] or 'never'}")
        elif a.cmd == "passwd":
            A.set_password(a.email, _ask_password(a.email), must_change=False)
            print("Password changed.")
        else:
            A.set_disabled(a.email, a.cmd == "disable")
            print(f"{a.email.lower()} is now {'disabled' if a.cmd == 'disable' else 'enabled'}.")
    except ValueError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
