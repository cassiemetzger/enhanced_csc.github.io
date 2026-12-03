"""Routes for the ECSC account portal (everything lives under /ecsc)."""
import logging
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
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
        approved INTEGER NOT NULL DEFAULT 1, is_admin INTEGER NOT NULL DEFAULT 0,
        reset_pw_hash TEXT, reset_expires REAL,
        must_change_password INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS attempts (key TEXT, ts REAL);"""
_PASSWORD_RESET_TTL = 30 * 60
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
logger = logging.getLogger(__name__)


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
        if "reset_pw_hash" not in columns:
            g.ecsc_udb.execute("ALTER TABLE users ADD COLUMN reset_pw_hash TEXT")
        if "reset_expires" not in columns:
            g.ecsc_udb.execute("ALTER TABLE users ADD COLUMN reset_expires REAL")
        if "must_change_password" not in columns:
            g.ecsc_udb.execute(
                "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0"
            )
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
        if must_change_password(session["ecsc_uid"]) and request.endpoint != "ecsc.change_password":
            return redirect(url_for("ecsc.change_password"))
        return f(*a, **k)
    return w


def must_change_password(user_id):
    row = users_db().execute(
        "SELECT must_change_password FROM users WHERE id=?", (user_id,)
    ).fetchone()
    return row is None or bool(row["must_change_password"])


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        uid = session.get("ecsc_uid")
        if uid is None:
            return redirect(url_for("ecsc.login", next=request.full_path if request.method == "GET" else None))
        if must_change_password(uid):
            return redirect(url_for("ecsc.change_password"))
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


def _send_temporary_password(email, temporary_password):
    host = common.setting("ECSC_SMTP_HOST")
    sender = common.setting("ECSC_SMTP_FROM")
    if not host or not sender:
        raise RuntimeError("ECSC_SMTP_HOST and ECSC_SMTP_FROM must be configured")

    port = int(common.setting("ECSC_SMTP_PORT", default="587"))
    username = common.setting("ECSC_SMTP_USERNAME")
    password = common.setting("ECSC_SMTP_PASSWORD")
    use_ssl = common.setting("ECSC_SMTP_USE_SSL", default="0") == "1"
    use_tls = common.setting("ECSC_SMTP_USE_TLS", default="1") == "1"
    message = EmailMessage()
    message["Subject"] = "Your temporary eCSC password"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        "A temporary password was requested for your eCSC account.\n\n"
        f"Temporary password: {temporary_password}\n\n"
        "Sign in with this password within 30 minutes. You will be asked to "
        "choose a new password before accessing your account. If you did not "
        "request this, you can ignore this email."
    )

    smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    smtp_options = {"context": ssl.create_default_context()} if use_ssl else {}
    with smtp_class(host, port, timeout=15, **smtp_options) as smtp:
        if use_tls and not use_ssl:
            smtp.starttls(context=ssl.create_default_context())
        if username:
            smtp.login(username, password or "")
        smtp.send_message(message)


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
            supplied_password = request.form.get("password", "")
            valid_password = bool(u and check_password_hash(u["pw_hash"], supplied_password))
            valid_temporary_password = bool(
                u
                and u["reset_pw_hash"]
                and u["reset_expires"]
                and u["reset_expires"] >= time.time()
                and check_password_hash(u["reset_pw_hash"], supplied_password)
            )
            if u and (valid_password or valid_temporary_password):
                if not u["approved"]:
                    flash("Your account request is awaiting approval.", "info")
                    return render_template("ecsc/login.html")
                must_change_password = bool(u["must_change_password"] or valid_temporary_password)
                if valid_temporary_password:
                    users_db().execute(
                        "UPDATE users SET must_change_password=1,reset_pw_hash=NULL,"
                        "reset_expires=NULL WHERE id=?",
                        (u["id"],),
                    )
                    users_db().commit()
                session.clear()
                session["ecsc_uid"], session["ecsc_email"] = u["id"], u["email"]
                if must_change_password:
                    session["ecsc_password_change_required"] = True
                session.permanent = True
                if must_change_password:
                    return redirect(url_for("ecsc.change_password"))
                return redirect(_safe_next(request.args.get("next")))
            users_db().execute("INSERT INTO attempts VALUES (?,?)", (key, time.time()))
            users_db().commit()
            flash("Invalid email or password.", "error")
    return render_template("ecsc/login.html")


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        key = f"password-reset|{request.remote_addr}"
        if _throttled(key):
            logger.warning("Password reset request rate limit reached for %s", request.remote_addr)
        else:
            users_db().execute("INSERT INTO attempts VALUES (?,?)", (key, time.time()))
            users_db().commit()
            if _EMAIL_RE.fullmatch(email):
                user = users_db().execute(
                    "SELECT id FROM users WHERE email=?", (email,)
                ).fetchone()
                if user:
                    temporary_password = secrets.token_urlsafe(24)
                    try:
                        _send_temporary_password(email, temporary_password)
                    except (OSError, RuntimeError, smtplib.SMTPException, ValueError):
                        logger.exception("Could not send temporary password email")
                    else:
                        users_db().execute(
                            "UPDATE users SET reset_pw_hash=?,reset_expires=? WHERE id=?",
                            (
                                generate_password_hash(temporary_password),
                                time.time() + _PASSWORD_RESET_TTL,
                                user["id"],
                            ),
                        )
                        users_db().commit()
        flash(
            "If an account exists for that email, a temporary password will be sent shortly.",
            "info",
        )
        return redirect(url_for("ecsc.forgot_password"))
    return render_template("ecsc/forgot_password.html")


@bp.route("/change-password", methods=["GET", "POST"])
def change_password():
    user_id = session.get("ecsc_uid")
    if user_id is None:
        return redirect(url_for("ecsc.login"))
    user = users_db().execute(
        "SELECT email,pw_hash,must_change_password FROM users WHERE id=?",
        (user_id,),
    ).fetchone()
    if user is None:
        session.clear()
        return redirect(url_for("ecsc.login"))

    must_change = bool(user["must_change_password"])
    if request.method == "POST":
        new_password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        error = None
        if not must_change and not check_password_hash(
            user["pw_hash"], request.form.get("current_password", "")
        ):
            error = "Current password is incorrect."
        elif len(new_password) < 10:
            error = "Password must be at least 10 characters."
        elif new_password != confirmation:
            error = "The new passwords do not match."
        if error:
            flash(error, "error")
        else:
            users_db().execute(
                "UPDATE users SET pw_hash=?,must_change_password=0,"
                "reset_pw_hash=NULL,reset_expires=NULL WHERE id=?",
                (generate_password_hash(new_password), user_id),
            )
            users_db().commit()
            session.pop("ecsc_password_change_required", None)
            flash("Your password has been updated.", "ok")
            return redirect(url_for("ecsc.profile"))
    return render_template("ecsc/change_password.html", must_change=must_change)


@bp.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    user_id = session["ecsc_uid"]
    user = users_db().execute(
        "SELECT email,institution,pw_hash FROM users WHERE id=?", (user_id,)
    ).fetchone()
    if user is None:
        session.clear()
        return redirect(url_for("ecsc.login"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        institution = request.form.get("institution", "").strip()
        error = None
        if not check_password_hash(user["pw_hash"], request.form.get("current_password", "")):
            error = "Current password is incorrect."
        elif not _EMAIL_RE.fullmatch(email) or len(email) > 254:
            error = "Enter a valid email address."
        elif not institution:
            error = "Enter your institution."
        elif len(institution) > 200:
            error = "Institution must be 200 characters or fewer."
        if error:
            flash(error, "error")
        else:
            try:
                users_db().execute(
                    "UPDATE users SET email=?,institution=? WHERE id=?",
                    (email, institution, user_id),
                )
                users_db().commit()
            except sqlite3.IntegrityError:
                users_db().rollback()
                flash("An account with that email already exists.", "error")
            else:
                session["ecsc_email"] = email
                flash("Your account details have been updated.", "ok")
                return redirect(url_for("ecsc.profile"))
    return render_template("ecsc/profile.html", user=user)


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


@bp.route("/sign-out")
def sign_out():
    if "ecsc_uid" not in session:
        return redirect(url_for("ecsc.login"))
    return render_template("ecsc/sign_out.html")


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
