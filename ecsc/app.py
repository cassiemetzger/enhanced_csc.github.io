"""ECSC account portal: sign-in required to browse / download catalog data and spectra."""
import json
import os
import re
import secrets
import sqlite3
import time
from functools import wraps

import click
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import common
from .common import qcol

app = Flask(__name__)
common.DATA.mkdir(parents=True, exist_ok=True)


def _secret():
    for key in ("ECSC_SECRET_KEY", "IMBH_SECRET_KEY", "PORTAL_SECRET_KEY"):
        if os.environ.get(key):
            return os.environ[key]
    f = common.DATA / "secret_key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text()


app.config.update(
    SECRET_KEY=_secret(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=any(
        os.environ.get(key) == "1"
        for key in ("ECSC_HTTPS", "IMBH_HTTPS", "PORTAL_HTTPS")
    ),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 14,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)
SITE_TITLE = os.environ.get("ECSC_TITLE", os.environ.get("PORTAL_TITLE", "ECSC Candidate Sample"))
INVITE_CODE = os.environ.get(
    "ECSC_INVITE_CODE", os.environ.get("IMBH_INVITE_CODE", os.environ.get("PORTAL_INVITE_CODE"))
)
# registration: "code" (needs an invite code), "open", or "closed" (add users via CLI)
REG_MODE = os.environ.get(
    "ECSC_REGISTRATION",
    os.environ.get(
        "IMBH_REGISTRATION",
        os.environ.get("PORTAL_REGISTRATION", "code" if INVITE_CODE else "closed"),
    ),
)


# ---------------------------------------------------------------- users db
def users_db():
    if "udb" not in g:
        g.udb = sqlite3.connect(common.USERS_DB)
        g.udb.row_factory = sqlite3.Row
        g.udb.executescript("""
            CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
                name TEXT, pw_hash TEXT NOT NULL, created REAL);
            CREATE TABLE IF NOT EXISTS attempts (key TEXT, ts REAL);""")
    return g.udb


def cat_db():
    if "cdb" not in g:
        g.cdb = common.catalog_con()
    return g.cdb


@app.teardown_appcontext
def _close(_):
    for k in ("udb", "cdb"):
        db = g.pop(k, None)
        if db is not None:
            db.close()


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session:
            return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
        return f(*a, **k)
    return w


# ---------------------------------------------------------------- csrf + headers
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals.update(csrf_token=csrf_token, site_title=SITE_TITLE)


@app.before_request
def _csrf():
    if request.method == "POST":
        sent, expected = request.form.get("csrf", ""), session.get("csrf")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Bad CSRF token")


@app.after_request
def _headers(r):
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "same-origin"
    if "uid" in session:
        r.headers["Cache-Control"] = "private, no-store"
    return r


# ---------------------------------------------------------------- auth views
def _throttled(key):
    db = users_db()
    db.execute("DELETE FROM attempts WHERE ts < ?", (time.time() - 900,))
    n = db.execute("SELECT COUNT(*) FROM attempts WHERE key=?", (key,)).fetchone()[0]
    return n >= 8


def _safe_next(n):
    return n if n and n.startswith("/") and not n.startswith("//") else url_for("catalog")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        key = f"{request.remote_addr}|{email}"
        if _throttled(key):
            flash("Too many failed attempts. Try again in 15 minutes.", "error")
        else:
            u = users_db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if u and check_password_hash(u["pw_hash"], request.form.get("password", "")):
                session.clear()
                session["uid"], session["email"] = u["id"], u["email"]
                session.permanent = True
                return redirect(_safe_next(request.args.get("next")))
            users_db().execute("INSERT INTO attempts VALUES (?,?)", (key, time.time()))
            users_db().commit()
            flash("Invalid email or password.", "error")
    return render_template("login.html", reg_mode=REG_MODE)


@app.route("/register", methods=["GET", "POST"])
def register():
    if REG_MODE == "closed":
        abort(404)
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        err = None
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            err = "Enter a valid email address."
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
            users_db().execute("INSERT INTO users (email,name,pw_hash,created) VALUES (?,?,?,?)",
                               (email, request.form.get("name", "").strip(), generate_password_hash(pw), time.time()))
            users_db().commit()
            flash("Account created. Please sign in.", "ok")
            return redirect(url_for("login"))
    return render_template("register.html", reg_mode=REG_MODE)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.cli.command("add-user")
@click.argument("email")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def add_user(email, password):
    """Create (or reset the password of) a user:  flask --app app add-user you@inst.edu"""
    db = sqlite3.connect(common.USERS_DB)
    db.executescript("""CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
        name TEXT, pw_hash TEXT NOT NULL, created REAL);
        CREATE TABLE IF NOT EXISTS attempts (key TEXT, ts REAL);""")
    db.execute("INSERT INTO users (email,pw_hash,created) VALUES (?,?,?) "
               "ON CONFLICT(email) DO UPDATE SET pw_hash=excluded.pw_hash",
               (email.lower(), generate_password_hash(password), time.time()))
    db.commit()
    click.echo(f"user {email} saved")


# ---------------------------------------------------------------- catalog list
LIST_COLS = [  # (column, header, kind)
    ("name", "Source", "text"), ("ra", "RA", "num"), ("dec", "Dec", "num"),
    ("Rec_Z", "z", "num"), ("z_source", "z src", "text"), ("survey", "Survey", "text"),
    ("CSC_b_lum", "L_X (b)", "sci"), ("xray_agn", "X-ray AGN", "bool"),
    ("IR_AGN_wedge", "IR AGN", "bool"), ("BPT_CLASS", "BPT", "text"),
    ("OUTFLOW", "Outflow", "bool"), ("BROAD", "Broad", "bool"),
    ("has_fit", "Fit", "bool"), ("has_spectrum", "Spectrum", "bool"),
]
SORTABLE = {c for c, _, _ in LIST_COLS}


def build_filter(args):
    where, p = [], []
    q = args.get("q", "").strip()
    if q:
        where.append("name LIKE ?")
        p.append(f"%{q}%")
    if args.get("survey") in ("sdss", "desi", "none"):
        where.append("survey = ?")
        p.append(args["survey"])
    for key, col in (("fit", "has_fit"), ("spec", "has_spectrum"), ("xray", "xray_agn"),
                     ("outflow", "OUTFLOW"), ("broad", "BROAD")):
        if args.get(key) in ("0", "1"):
            where.append(f"COALESCE({qcol(col)},0) = ?")
            p.append(int(args[key]))
    if args.get("bpt") in ("AGN", "COMPOSITE", "LINER", "STARFORMING"):
        where.append("BPT_CLASS = ?")
        p.append(args["bpt"])
    for key, op in (("zmin", ">="), ("zmax", "<=")):
        try:
            v = float(args.get(key, ""))
            where.append(f"Rec_Z {op} ?")
            p.append(v)
        except ValueError:
            pass
    return (" WHERE " + " AND ".join(where)) if where else "", p


@app.route("/")
@login_required
def index():
    return redirect(url_for("catalog"))


@app.route("/catalog")
@login_required
def catalog():
    where, p = build_filter(request.args)
    sort = request.args.get("sort", "name")
    sort = sort if sort in SORTABLE else "name"
    desc = request.args.get("dir") == "desc"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    per = 50
    db = cat_db()
    total = db.execute(f"SELECT COUNT(*) FROM sources{where}", p).fetchone()[0]
    cols = ", ".join(["id"] + [qcol(c) for c, _, _ in LIST_COLS])
    rows = db.execute(f"SELECT {cols} FROM sources{where} ORDER BY {qcol(sort)} {'DESC' if desc else 'ASC'} "
                      f"NULLS LAST, id LIMIT ? OFFSET ?", p + [per, (page - 1) * per]).fetchall()
    stats = db.execute("SELECT COUNT(*), SUM(has_fit), SUM(has_spectrum) FROM sources").fetchone()
    pages = max(1, -(-total // per))
    qs = {k: v for k, v in request.args.items() if k not in ("page",)}
    return render_template("catalog.html", rows=rows, cols=LIST_COLS, total=total, page=page, pages=pages,
                           args=request.args, qs=qs, sort=sort, desc=desc, stats=stats)


# ---------------------------------------------------------------- source page
GROUPS = [
    ("X-ray (Chandra Source Catalog)", ["name", "ra", "dec", "gal_l", "gal_b", "significance", "CSC_b_lum", "xray_agn",
                                         "flux_aper_b", "flux_aper_h", "flux_aper_m", "flux_aper_s", "hard_hm", "hard_hs", "hard_ms",
                                         "powlaw_gamma", "powlaw_nh", "flux_powlaw", "var_flag", "pileup_flag"]),
    ("Redshift & optical spectrum", ["Rec_Z", "z_source", "survey", "source_file", "spec_sdss_plate", "spec_sdss_mjd",
                                      "spec_sdss_fiberid", "spec_desi_tile", "spec_desi_lastnight", "spec_desi_fiberid",
                                      "SDSS_CLASS", "SDSS_SUBCLASS", "DESI_SPECTYPE", "SDSS_MAG_G_AB", "DESI_MAG_G_AB"]),
    ("Infrared (WISE)", ["WISE_w1mpro", "WISE_w2mpro", "WISE_w3mpro", "WISE_w4mpro", "WISE_w1_w2", "IR_AGN_wedge", "IR_AGN_line"]),
    ("Spectral-fit summary", ["z", "Lum_Xray", "BPT_CLASS", "OUTFLOW", "BROAD", "MBH_halpha", "E_MBH_halpha", "MBH_hbeta",
                              "E_MBH_hbeta", "MBH_MgII", "MBH_CIV", "Mstar_g", "M_g", "L_g", "EBV", "DL",
                              "FWHM_ST", "FWHM_NL", "FWHM_OUT", "FWHM_BL", "FLAG0", "FLAG1", "FLAG2", "FLAG3",
                              "FLAG4", "FLAG5", "FLAG0_DETAILED", "FLAG2_DETAILED", "NBURSTS_file"]),
]
LINE_RE = re.compile(r"^(E_)?(.+)_(NL|OUT|BL)$")


def fmt(v):
    if v is None:
        return "—"
    if isinstance(v, float):
        if v != v:
            return "—"
        return f"{v:.6g}" if (abs(v) >= 1e-3 or v == 0) and abs(v) < 1e6 else f"{v:.4e}"
    return str(v)


app.jinja_env.filters["fmt"] = fmt


@app.route("/source/<int:sid>")
@login_required
def source(sid):
    db = cat_db()
    r = db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
    if r is None:
        abort(404)
    d = dict(r)
    meta = common.column_meta(db)
    shown = set()
    groups = []
    for title, cols in GROUPS:
        items = [(c, d[c]) for c in cols if c in d and d[c] is not None and d[c] == d[c]]
        shown |= {c for c, _ in items}
        if items:
            groups.append((title, items))
    lines = {}
    for c in meta["fit"]:
        m = LINE_RE.match(c)
        if not m or c.startswith(("FWHM_", "E_FWHM_")):
            continue
        err, line, comp = m.groups()
        v = d.get(c)
        if v is None or v != v:
            continue
        lines.setdefault(line, {}).setdefault(comp, [None, None])[1 if err else 0] = v
        shown.add(c)
    other = [(c, d[c]) for c in meta["catalog"] if c not in shown and d[c] is not None and d[c] == d[c]]
    nxt = db.execute("SELECT id FROM sources WHERE id>? ORDER BY id LIMIT 1", (sid,)).fetchone()
    prv = db.execute("SELECT id FROM sources WHERE id<? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
    return render_template("source.html", s=d, groups=groups, lines=lines, other=other,
                           nxt=nxt and nxt[0], prv=prv and prv[0])


@app.route("/api/spectrum/<int:sid>")
@login_required
def api_spectrum(sid):
    r = cat_db().execute("SELECT name FROM sources WHERE id=?", (sid,)).fetchone()
    if r is None:
        abort(404)
    sp = common.load_spectrum(r["name"])
    if sp is None:
        return jsonify(error="no spectrum available"), 404
    return jsonify(sp)


if __name__ == "__main__":
    app.run(debug=False, port=int(os.environ.get("PORT", 8000)))
