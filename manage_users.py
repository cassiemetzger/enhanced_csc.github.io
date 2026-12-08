#!/usr/bin/env python3
"""List users and fix their institution (or name) in the site's users.db.

Run from /opt/csc-agn with the same data folder the website uses:

  sudo -u cscagn env IMBH_DATA=/var/lib/csc-agn/appdata \
      /opt/csc-agn/.venv/bin/python manage_users.py list
  sudo -u cscagn env IMBH_DATA=/var/lib/csc-agn/appdata \
      /opt/csc-agn/.venv/bin/python manage_users.py set-institution EMAIL "Full Institution Name"
  ... manage_users.py set-name EMAIL "First Last"

Only these commands exist; passwords and approvals are not touched.
"""
import shutil
import sqlite3
import sys
import time

from ecsc.common import USERS_DB


def connect():
    con = sqlite3.connect(USERS_DB)
    con.row_factory = sqlite3.Row
    return con


def main(argv):
    if not argv or argv[0] not in {"list", "set-institution", "set-name"}:
        print(__doc__)
        return 1
    print("Database:", USERS_DB)
    con = connect()
    if argv[0] == "list":
        for r in con.execute("SELECT id,email,name,institution,approved,is_admin FROM users ORDER BY id"):
            print(f"{r['id']:>3}  {r['email']:<35} {'approved' if r['approved'] else 'PENDING ':<8} "
                  f"{'admin ' if r['is_admin'] else '      '} {r['name'] or '-':<20} | {r['institution'] or '-'}")
        return 0
    if len(argv) != 3:
        print(__doc__)
        return 1
    column = "institution" if argv[0] == "set-institution" else "name"
    email, value = argv[1].strip().lower(), " ".join(argv[2].split())
    if not value or len(value) > 200:
        print("Value must be 1-200 characters.")
        return 1
    backup = f"{USERS_DB}.{int(time.time())}.bak"
    shutil.copy2(USERS_DB, backup)
    changed = con.execute(f"UPDATE users SET {column}=? WHERE email=?", (value, email)).rowcount
    con.commit()
    if not changed:
        print(f"No user with email {email}. Backup left at {backup}")
        return 1
    print(f"Updated {column} for {email} -> {value!r}\nBackup: {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))