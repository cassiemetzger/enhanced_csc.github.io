"""Routes for the ECSC account portal (everything lives under /ecsc)."""
import re
import secrets
import sqlite3
import time
from datetime import datetime
from functools import wraps

import click
from flask import (Blueprint, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import common

bp = Blueprint("ecsc", __name__, template_folder="templates", static_folder="static", static_url_path="/static")

# registration: "closed", "code" (needs ECSC_INVITE_CODE), or "open"; all new accounts require approval
INVITE_CODE = common.setting("ECSC_INVITE_CODE", "IMBH_INVITE_CODE", "PORTAL_INVITE_CODE")
REG_MODE = common.setting(
    "ECSC_REGISTRATION", "IMBH_REGISTRATION", "PORTAL_REGISTRATION",
    default="code" if INVITE_CODE else "open",
)
_USERS_SQL = """
    CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
        name TEXT, institution TEXT, pw_hash TEXT NOT NULL, created REAL,
        approved INTEGER NOT NULL DEFAULT 1, is_admin INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS attempts (key TEXT, ts REAL);"""


# ---------------------------------------------------------------- db handles
def users_db():
    if "ecsc_udb" not in g:
        common.DATA.mkdir(parents=True, exist_ok=True)
        g.ecsc_udb = sqlite3.connect(common.USERS_DB)
        g.ecsc_udb.row_factory = sqlite3.Row
        g.ecsc_udb.executescript(_USERS_SQL)
        columns = {row["name"] for row in g.ecsc_udb.execute("PRAGMA table_info(users)")}
        if "institution" not in columns:
            g.ecsc_udb.execute("ALTER TABLE users ADD COLUMN institution TEXT")
        if "approved" not in columns:
            g.ecsc_udb.execute("ALTER TABLE users ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
        if "is_admin" not in columns:
            g.ecsc_udb.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        g.ecsc_udb.commit()
    return g.ecsc_udb


@bp.teardown_app_request
def _close(_):
    for k in ("ecsc_udb",):
        db = g.pop(k, None)
        if db is not None:
            db.close()


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "ecsc_uid" not in session:
            return redirect(url_for("ecsc.login", next=request.full_path if request.method == "GET" else None))
        return f(*a, **k)
    return w


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        uid = session.get("ecsc_uid")
        if uid is None:
            return redirect(url_for("ecsc.login", next=request.full_path if request.method == "GET" else None))
        admin = users_db().execute(
            "SELECT 1 FROM users WHERE id=? AND approved=1 AND is_admin=1", (uid,)
        ).fetchone()
        if admin is None:
            abort(403)
        return f(*a, **k)
    return w


# ---------------------------------------------------------------- csrf + headers (blueprint-only)
def csrf_token():
    if "ecsc_csrf" not in session:
        session["ecsc_csrf"] = secrets.token_hex(16)
    return session["ecsc_csrf"]


@bp.context_processor
def _ctx():
    is_admin = False
    pending_count = 0
    uid = session.get("ecsc_uid")
    if uid is not None:
        admin = users_db().execute(
            "SELECT 1 FROM users WHERE id=? AND approved=1 AND is_admin=1", (uid,)
        ).fetchone()
        is_admin = admin is not None
        if is_admin:
            pending_count = users_db().execute(
                "SELECT COUNT(*) FROM users WHERE approved=0"
            ).fetchone()[0]
    return dict(csrf_token=csrf_token, ecsc_reg_mode=REG_MODE,
                ecsc_is_admin=is_admin, ecsc_pending_count=pending_count)


@bp.before_request
def _csrf():
    if request.method == "POST":
        sent, expected = request.form.get("csrf", ""), session.get("ecsc_csrf")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Bad CSRF token")


@bp.after_request
def _headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    if "ecsc_uid" in session:
        r.headers["Cache-Control"] = "private, no-store"
    return r


# ---------------------------------------------------------------- auth
def _throttled(key):
    db = users_db()
    db.execute("DELETE FROM attempts WHERE ts < ?", (time.time() - 900,))
    return db.execute("SELECT COUNT(*) FROM attempts WHERE key=?", (key,)).fetchone()[0] >= 8


def _safe_next(n):
    return n if n and n.startswith("/") and not n.startswith("//") else url_for("source_search")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        key = f"{request.remote_addr}|{email}"
        if _throttled(key):
            flash("Too many failed attempts. Try again in 15 minutes.", "error")
        else:
            u = users_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if u and check_password_hash(u["pw_hash"], request.form.get("password", "")):
                if not u["approved"]:
                    flash("Your account request is awaiting approval.", "info")
                    return render_template("ecsc/login.html")
                session.clear()
                session["ecsc_uid"], session["ecsc_email"] = u["id"], u["email"]
                session.permanent = True
                return redirect(_safe_next(request.args.get("next")))
            users_db().execute("INSERT INTO attempts VALUES (?,?)", (key, time.time()))
            users_db().commit()
            flash("Invalid email or password.", "error")
    return render_template("ecsc/login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if REG_MODE == "closed":
        abort(404)
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        institution = request.form.get("institution", "").strip()
        err = None
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            err = "Enter a valid email address."
        elif not institution:
            err = "Enter your institution."
        elif len(institution) > 200:
            err = "Institution must be 200 characters or fewer."
        elif len(pw) < 10:
            err = "Password must be at least 10 characters."
        elif REG_MODE == "code" and not secrets.compare_digest(
                request.form.get("code", ""), INVITE_CODE or "\0"):
            err = "Invalid invite code."
        elif users_db().execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            err = "An account with that email already exists."
        if err:
            flash(err, "error")
        else:
            users_db().execute(
                "INSERT INTO users (email,name,institution,pw_hash,created,approved) VALUES (?,?,?,?,?,0)",
                (
                    email,
                    request.form.get("name", "").strip(),
                    institution,
                    generate_password_hash(pw),
                    time.time(),
                )
            )
            users_db().commit()
            flash("Your account request was submitted. You can sign in once it has been approved.", "ok")
            return redirect(url_for("ecsc.login"))
    return render_template("ecsc/register.html")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("ecsc.login"))


@bp.cli.command("add-user")
@click.argument("email")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def add_user(email, password):
    """Create a user or reset an existing user's password."""
    common.DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(common.USERS_DB)
    db.executescript(_USERS_SQL)
    db.execute("INSERT INTO users (email,pw_hash,created) VALUES (?,?,?) "
               "ON CONFLICT(email) DO UPDATE SET pw_hash=excluded.pw_hash",
               (email.lower(), generate_password_hash(password), time.time()))
    db.commit()
    click.echo(f"user {email} saved")


@bp.cli.command("grant-admin")
@click.argument("email")
def grant_admin(email):
    """Approve an account and grant it access to review account requests."""
    common.DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(common.USERS_DB)
    db.executescript(_USERS_SQL)
    columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
    if "approved" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
    if "is_admin" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
    row = db.execute("SELECT id FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    if row is None:
        db.close()
        raise click.ClickException("No account found. Create an account first, then grant admin access.")
    db.execute("UPDATE users SET approved=1,is_admin=1 WHERE id=?", (row[0],))
    db.commit()
    db.close()
    click.echo(f"Admin access granted to {email}")


@bp.route("/")
@login_required
def index():
    return redirect(url_for("source_search"))


@bp.route("/catalog")
@login_required
def catalog():
    return redirect(url_for("source_search"))


@bp.route("/admin/accounts")
@admin_required
def admin_accounts():
    db = users_db()
    rows = db.execute(
        "SELECT id,email,name,institution,created FROM users WHERE approved=0 ORDER BY created,id"
    ).fetchall()
    approved_users = db.execute(
        "SELECT email,name,institution,created,is_admin FROM users "
        "WHERE approved=1 ORDER BY created DESC,id DESC"
    ).fetchall()
    return render_template(
        "ecsc/admin_accounts.html", requests=rows, users=approved_users
    )


@bp.route("/admin/accounts/<int:user_id>/approve", methods=["POST"])
@admin_required
def approve_account(user_id):
    changed = users_db().execute(
        "UPDATE users SET approved=1 WHERE id=? AND approved=0", (user_id,)
    ).rowcount
    users_db().commit()
    flash("Account approved." if changed else "That request is no longer pending.", "ok" if changed else "info")
    return redirect(url_for("ecsc.admin_accounts"))


@bp.route("/admin/accounts/<int:user_id>/reject", methods=["POST"])
@admin_required
def reject_account(user_id):
    changed = users_db().execute(
        "DELETE FROM users WHERE id=? AND approved=0", (user_id,)
    ).rowcount
    users_db().commit()
    flash("Account request rejected." if changed else "That request is no longer pending.", "ok" if changed else "info")
    return redirect(url_for("ecsc.admin_accounts"))


bp.add_app_template_filter(
    lambda value: datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M") if value else "—",
    "ecsc_datetime",
)
