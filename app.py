from pathlib import Path
import csv
import io
import math
import json
import logging
import os
import sqlite3
import tempfile
from functools import wraps

import numpy as np
from astropy.io import fits
from astropy.table import Table
from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request, send_file,
    session, stream_with_context, url_for,
)
import gdown

app = Flask(__name__)

# IMBH: sign-in portal for the IMBH sample, mounted at /imbh (see imbh/ and INTEGRATION.md)
from imbh import init_imbh
init_imbh(app)
STORAGE_BACKEND = os.environ.get("CSC_AGN_STORAGE_BACKEND", "local").strip().lower()
if STORAGE_BACKEND not in {"local", "r2"}:
    raise ValueError("CSC_AGN_STORAGE_BACKEND must be either 'local' or 'r2'.")
DEFAULT_DATA_DIR = (
    Path("/tmp/csc_agn_data")
    if STORAGE_BACKEND == "r2"
    else Path(__file__).parent / "data"
)
DATA_DIR = Path(os.environ.get("CSC_AGN_DATA_CACHE", DEFAULT_DATA_DIR))
DATA_FILE = Path(os.environ.get(
    "CSC_AGN_DATA_FILE", DATA_DIR / "CSC_AGN_prepared.fits"
))
SPECTRAL_DB = Path(os.environ.get(
    "CSC_AGN_SPECTRAL_DB",
    DATA_DIR / "CSC_AGN_spectral_fits.sqlite",
))
DRIVE_FILE_ID = "1lszZgVoO0X01oQq7IXQItBTqXD6U8aE8"
R2_BUCKET = os.environ.get("R2_BUCKET")
R2_CATALOG_KEY = os.environ.get("R2_CATALOG_KEY", "CSC_AGN_prepared.fits")
R2_SPECTRAL_DB_KEY = os.environ.get(
    "R2_SPECTRAL_DB_KEY", "CSC_AGN_spectral_fits.sqlite"
)
_r2_client_instance = None

# Boolean-like flag columns that can be overplotted in the viewer
FLAGS = ["IR_AGN_wedge", "IR_AGN_line", "Xray_AGN"]

# Extra columns shown in the info panel when a source is clicked.
# Add column names from your FITS table here, e.g. ["z", "log_Lx", "class"]
EXTRA_COLUMNS = []


# How each flag is labelled and coloured (keep in step with skyviewer.html)
FLAG_INFO = {
    "IR_AGN_wedge": ("IR AGN (Mateos+2012)", "#ff9f1c"),
    "IR_AGN_line": ("IR AGN (Assef+2013)", "#2ec4b6"),
    "Xray_AGN": ("X-ray AGN", "#ff4d6d"),
}

def ensure_data():
    """Make the catalog files available locally before serving requests."""
    if STORAGE_BACKEND == "r2":
        _ensure_r2_file(R2_CATALOG_KEY, DATA_FILE)
        _ensure_r2_file(R2_SPECTRAL_DB_KEY, SPECTRAL_DB)
    elif not DATA_FILE.exists():
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        print("Downloading data file from Google Drive (first run only)...")
        gdown.download(f"https://drive.google.com/uc?id={DRIVE_FILE_ID}", str(DATA_FILE), quiet=False)


def _r2_client():
    """Create the S3-compatible Cloudflare R2 client on first use."""
    global _r2_client_instance
    if _r2_client_instance is None:
        account_id = os.environ.get("R2_ACCOUNT_ID")
        access_key = os.environ.get("R2_ACCESS_KEY_ID")
        secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")
        if not R2_BUCKET or not all((account_id, access_key, secret_key)):
            raise RuntimeError(
                "R2 storage requires R2_BUCKET, R2_ACCOUNT_ID, "
                "R2_ACCESS_KEY_ID, and R2_SECRET_ACCESS_KEY."
            )
        try:
            import boto3
        except ImportError as exc:
            raise RuntimeError(
                "R2 storage requires boto3; install the application requirements."
            ) from exc
        endpoint = os.environ.get(
            "R2_ENDPOINT_URL", f"https://{account_id}.r2.cloudflarestorage.com"
        )
        _r2_client_instance = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="auto",
        )
    return _r2_client_instance


def _ensure_r2_file(object_key, destination):
    """Download a private R2 object atomically into the local data cache."""
    if destination.is_file() and destination.stat().st_size > 0:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=f"{destination.name}.", suffix=".part", dir=destination.parent
    )
    os.close(file_descriptor)
    temporary_path = Path(temporary_path)
    try:
        _r2_client().download_file(R2_BUCKET, object_key, str(temporary_path))
        if temporary_path.stat().st_size == 0:
            raise RuntimeError(f"Cloudflare R2 object '{object_key}' is empty.")
        if destination == DATA_FILE:
            with fits.open(temporary_path) as hdul:
                required_columns = {"name", "ra", "dec"}
                columns = (
                    {column.lower() for column in hdul[1].columns.names}
                    if len(hdul) > 1 and hdul[1].data is not None
                    else set()
                )
                if not required_columns.issubset(columns):
                    raise RuntimeError(
                        f"Cloudflare R2 object '{object_key}' is not a catalog FITS file."
                    )
        elif destination == SPECTRAL_DB:
            connection = sqlite3.connect(
                f"{temporary_path.resolve().as_uri()}?mode=ro", uri=True
            )
            try:
                integrity = connection.execute("PRAGMA quick_check").fetchone()
                if integrity is None or integrity[0] != "ok":
                    raise RuntimeError(
                        f"Cloudflare R2 object '{object_key}' is not a valid SQLite database."
                    )
                connection.execute(
                    "SELECT source_name, has_fit, fit_source, bpt_class, has_nbursts, "
                    "nbursts_file, data_json FROM spectral_fits LIMIT 0"
                )
            finally:
                connection.close()
        os.replace(temporary_path, destination)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise

ensure_data()
def clean_name(value):
    # FITS string columns often come back as bytes
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value).strip()


def jsonable(value):
    """Convert numpy/FITS values into something JSON can carry."""
    if value is np.ma.masked or value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, (np.floating, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return str(value).strip()


def to_bool(value):
    """Turn True/False, 1/0, 'T'/'F', 'yes'/'no' (or masked/NaN) into a Python bool."""
    if value is np.ma.masked or value is None:
        return False
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    if isinstance(value, str):
        return value.strip().lower() in {"true", "t", "1", "yes", "y"}
    try:
        f = float(value)
    except (TypeError, ValueError):
        return bool(value)
    return math.isfinite(f) and f != 0


def read_data():
    with fits.open(DATA_FILE) as hdul:
        table = Table(hdul[1].data)

    signed_in = "imbh_uid" in session
    fit_sources = get_fit_sources() if signed_in else {}

    # case-insensitive lookup of the flag columns
    lookup = {c.lower(): c for c in table.colnames}
    flag_cols = {}
    for flag in FLAGS:
        col = lookup.get(flag.lower())
        if col is None:
            print(f"Warning: column '{flag}' not found in {DATA_FILE.name}; treating as False")
        flag_cols[flag] = col

    extra_cols = []
    for name in EXTRA_COLUMNS:
        col = lookup.get(name.lower())
        if col is None:
            print(f"Warning: extra column '{name}' not found in {DATA_FILE.name}")
        else:
            extra_cols.append((name, col))

    records = []
    for source_id, row in enumerate(table):
        ra = float(row["ra"])
        dec = float(row["dec"])
        if not (math.isfinite(ra) and math.isfinite(dec)):
            continue  # skip rows without usable coordinates
        record = {
            "id": source_id,
            "RA": ra,
            "DEC": dec,
        }
        if not signed_in:
            records.append(record)
            continue
        record["name"] = clean_name(row["name"])
        fit = fit_sources.get(record["name"], (False, None, None, False, None))
        record["has_fit"], record["spectral_fit_source"] = fit[:2]
        for label, col in extra_cols:
            record[label] = jsonable(row[col])
        for flag, col in flag_cols.items():
            record[flag] = to_bool(row[col]) if col else False
        records.append(record)
    return records


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "imbh_uid" not in session:
            return redirect(url_for("imbh.login", next=request.full_path))
        return view(*args, **kwargs)
    return wrapped


# ---------- single-source pages ----------

_cache = {
    "mtime": None, "table": None, "index": None, "names": None,
    "luminosities": None, "redshifts": None,
}
_fit_cache = {"mtime": None, "sources": None, "missing_logged": False}
_search_fit_cache = {"mtime": None, "bpt": None, "nbursts": None, "classes": None}


def _spectral_connection():
    return sqlite3.connect(f"{SPECTRAL_DB.resolve().as_uri()}?mode=ro", uri=True)


def get_fit_sources():
    """Return source -> (has_fit, fit source), refreshing when the supplement changes."""
    if not SPECTRAL_DB.exists():
        if not _fit_cache["missing_logged"]:
            logging.warning(
                "Spectral-fit supplement %s is missing; run python -m imbh.prepare_main_catalog "
                "with the base FITS and both results files.",
                SPECTRAL_DB,
            )
            _fit_cache["missing_logged"] = True
        return {}
    mtime = SPECTRAL_DB.stat().st_mtime
    if _fit_cache["mtime"] != mtime:
        connection = _spectral_connection()
        try:
            rows = connection.execute(
                "SELECT source_name, has_fit, fit_source, bpt_class, has_nbursts, nbursts_file "
                "FROM spectral_fits"
            ).fetchall()
        finally:
            connection.close()
        _fit_cache.update(
            mtime=mtime,
            sources={
                name: (bool(has_fit), fit_source, bpt_class, bool(has_nbursts), nbursts_file)
                for name, has_fit, fit_source, bpt_class, has_nbursts, nbursts_file in rows
            },
        )
    return _fit_cache["sources"]


def get_search_fit_data():
    """Return per-row fit-search arrays and the available BPT classes."""
    get_fit_sources()
    mtime = (_fit_cache["mtime"], _cache["mtime"])
    if _search_fit_cache["mtime"] != mtime or _search_fit_cache["bpt"] is None:
        sources = _fit_cache["sources"] or {}
        names = _cache["names"]
        bpt = [sources.get(name, (False, None, None, False, None))[2] or "" for name in names]
        nbursts = [sources.get(name, (False, None, None, False, None))[3] for name in names]
        _search_fit_cache.update(
            mtime=mtime,
            bpt=np.asarray(bpt, dtype=str),
            nbursts=np.asarray(nbursts, dtype=bool),
            classes=sorted({value for value in bpt if value}),
        )
    return _search_fit_cache["bpt"], _search_fit_cache["nbursts"], _search_fit_cache["classes"]


def get_fit_data(name):
    """Return the merged fit data for one source, if it has a spectral fit."""
    if not SPECTRAL_DB.exists():
        get_fit_sources()
        return None
    connection = _spectral_connection()
    try:
        result = connection.execute(
            "SELECT fit_source, data_json FROM spectral_fits WHERE source_name=?",
            (name,),
        ).fetchone()
    finally:
        connection.close()
    if result is None:
        return None
    fit_source, data_json = result
    values = json.loads(data_json)
    return [("Spectral fit source", fit_source)] + [
        (column, display_value(column, value)) for column, value in values.items()
    ]


def get_table():
    """Read the FITS table once and reload it only if the file changes."""
    mtime = DATA_FILE.stat().st_mtime
    if _cache["mtime"] != mtime:
        with fits.open(DATA_FILE) as hdul:
            table = Table(hdul[1].data)
        index = {}
        names = []
        for i, value in enumerate(table["name"]):
            name = clean_name(value)
            names.append(name)
            index.setdefault(name.lower(), i)
        luminosity_col = next((c for c in table.colnames if c.lower() == "csc_b_lum"), None)
        luminosities = (
            np.asarray(table[luminosity_col], dtype=float)
            if luminosity_col
            else np.full(len(table), np.nan)
        )
        lookup = {column.lower(): column for column in table.colnames}
        redshift_col = lookup.get("rec_z")
        redshifts = (
            np.asarray(table[redshift_col], dtype=float)
            if redshift_col
            else np.full(len(table), np.nan)
        )
        ir_wedge = np.fromiter(
            (to_bool(value) for value in table[lookup["ir_agn_wedge"]]),
            dtype=bool, count=len(table),
        ) if "ir_agn_wedge" in lookup else np.zeros(len(table), dtype=bool)
        ir_line = np.fromiter(
            (to_bool(value) for value in table[lookup["ir_agn_line"]]),
            dtype=bool, count=len(table),
        ) if "ir_agn_line" in lookup else np.zeros(len(table), dtype=bool)
        _cache.update(
            mtime=mtime, table=table, index=index, names=names, luminosities=luminosities,
            redshifts=redshifts,
            ir_wedge=ir_wedge, ir_line=ir_line,
        )
    return _cache["table"], _cache["index"]


def display_value(column, value):
    """Format a table cell as text for the detail page."""
    if value is np.ma.masked or value is None:
        return "\u2014"
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace").strip()
    if isinstance(value, (np.bool_, bool)):
        return "True" if value else "False"
    if isinstance(value, (np.integer, int)):
        return str(int(value))
    if isinstance(value, (np.floating, float)):
        f = float(value)
        if not math.isfinite(f):
            return "\u2014"
        if column.lower() in ("ra", "dec"):
            return f"{f:.6f}"
        return f"{f:.6g}"
    if hasattr(value, "tolist"):  # array-valued columns
        text = str(value.tolist())
        return text if len(text) < 200 else text[:197] + "..."
    return str(value).strip()


def sexagesimal(ra, dec):
    h = ra / 15
    hh, mm = int(h), int((h - int(h)) * 60)
    ss = ((h - hh) * 60 - mm) * 60
    sign = "-" if dec < 0 else "+"
    d = abs(dec)
    dd, dm = int(d), int((d - int(d)) * 60)
    ds = ((d - dd) * 60 - dm) * 60
    return f"{hh:02d}:{mm:02d}:{ss:05.2f}", f"{sign}{dd:02d}:{dm:02d}:{ds:04.1f}"


def render_source_row(table, row):
    lookup = {c.lower(): c for c in table.colnames}
    ra, dec = float(row[lookup["ra"]]), float(row[lookup["dec"]])
    ra_hms, dec_dms = sexagesimal(ra, dec)

    flags = []
    for key, (label, color) in FLAG_INFO.items():
        col = lookup.get(key.lower())
        flags.append({"label": label, "color": color, "set": bool(col and to_bool(row[col]))})

    source_name = clean_name(row[lookup["name"]])
    fit_columns = get_fit_data(source_name)
    columns = [("Has spectral fit", "Yes" if fit_columns else "No")]
    columns.extend((c, display_value(c, row[c])) for c in table.colnames)
    if fit_columns:
        columns.extend(fit_columns)
    return render_template(
        "source.html",
        name=source_name,
        ra=ra, dec=dec, ra_hms=ra_hms, dec_dms=dec_dms,
        flags=flags, columns=columns,
    )


@app.route("/source/<path:name>")
@login_required
def source(name):
    table, index = get_table()
    i = index.get(name.strip().lower())
    if i is None:
        abort(404)
    return render_source_row(table, table[i])


@app.route("/source/id/<int:source_id>")
@login_required
def source_by_id(source_id):
    table, _ = get_table()
    if source_id < 0 or source_id >= len(table):
        abort(404)
    return render_source_row(table, table[source_id])


@app.route("/sources")
@login_required
def source_search():
    table, _ = get_table()
    query = request.args.get("q", "").strip()
    min_text = request.args.get("lum_min", "").strip()
    max_text = request.args.get("lum_max", "").strip()
    redshift_min_text = request.args.get("redshift_min", "").strip()
    redshift_max_text = request.args.get("redshift_max", "").strip()
    bpt_filter = request.args.get("bpt", "").strip()
    wedge_filter = request.args.get("wedge", "")
    line_filter = request.args.get("line", "")
    nbursts_filter = request.args.get("nbursts", "")
    error = None
    try:
        lum_min = float(min_text) if min_text else None
        lum_max = float(max_text) if max_text else None
    except ValueError:
        lum_min = lum_max = None
        error = "Enter luminosity limits as numbers in erg/s."
    try:
        redshift_min = float(redshift_min_text) if redshift_min_text else None
        redshift_max = float(redshift_max_text) if redshift_max_text else None
    except ValueError:
        redshift_min = redshift_max = None
        error = "Enter redshift limits as numbers."
    if not error and ((lum_min is not None and not math.isfinite(lum_min)) or
                      (lum_max is not None and not math.isfinite(lum_max))):
        error = "Luminosity limits must be finite numbers."
    if not error and lum_min is not None and lum_max is not None and lum_min > lum_max:
        error = "Minimum luminosity must not exceed maximum luminosity."
    if not error and ((redshift_min is not None and not math.isfinite(redshift_min)) or
                      (redshift_max is not None and not math.isfinite(redshift_max))):
        error = "Redshift limits must be finite numbers."
    if not error and redshift_min is not None and redshift_max is not None and redshift_min > redshift_max:
        error = "Minimum redshift must not exceed maximum redshift."

    bpt_values, nbursts_values, bpt_classes = get_search_fit_data()
    if bpt_filter not in bpt_classes:
        bpt_filter = ""
    if wedge_filter not in {"", "0", "1"}:
        wedge_filter = ""
    if line_filter not in {"", "0", "1"}:
        line_filter = ""
    if nbursts_filter not in {"", "0", "1"}:
        nbursts_filter = ""

    source_ids = np.arange(len(table))
    luminosities = _cache["luminosities"]
    redshifts = _cache["redshifts"]
    wedge_values = _cache["ir_wedge"]
    line_values = _cache["ir_line"]
    if query:
        name_matches = np.fromiter(
            (query.casefold() in name.casefold() for name in _cache["names"]),
            dtype=bool, count=len(table),
        )
        source_ids = source_ids[name_matches]
    if not error and lum_min is not None:
        source_ids = source_ids[np.isfinite(luminosities[source_ids]) & (luminosities[source_ids] >= lum_min)]
    if not error and lum_max is not None:
        source_ids = source_ids[np.isfinite(luminosities[source_ids]) & (luminosities[source_ids] <= lum_max)]
    if not error and redshift_min is not None:
        source_ids = source_ids[np.isfinite(redshifts[source_ids]) & (redshifts[source_ids] >= redshift_min)]
    if not error and redshift_max is not None:
        source_ids = source_ids[np.isfinite(redshifts[source_ids]) & (redshifts[source_ids] <= redshift_max)]
    if bpt_filter:
        source_ids = source_ids[bpt_values[source_ids] == bpt_filter]
    if wedge_filter:
        source_ids = source_ids[wedge_values[source_ids] == (wedge_filter == "1")]
    if line_filter:
        source_ids = source_ids[line_values[source_ids] == (line_filter == "1")]
    if nbursts_filter:
        source_ids = source_ids[nbursts_values[source_ids] == (nbursts_filter == "1")]

    total = 0 if error else len(source_ids)
    page_size = 50
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    sort = request.args.get("sort", "name")
    if sort not in {"name", "luminosity", "redshift", "bpt", "wedge", "line", "nbursts"}:
        sort = "name"
    descending = request.args.get("dir") == "desc"
    if not error:
        if sort == "name":
            sort_values = np.asarray(_cache["names"])[source_ids]
            order = np.argsort(sort_values, kind="stable")
        elif sort == "luminosity":
            valid = np.isfinite(luminosities[source_ids])
            valid_ids = source_ids[valid]
            missing_ids = source_ids[~valid]
            order = np.argsort(luminosities[valid_ids], kind="stable")
            ordered_ids = valid_ids[order]
            if descending:
                ordered_ids = ordered_ids[::-1]
            source_ids = np.concatenate((ordered_ids, missing_ids))
            order = None
        elif sort == "bpt":
            valid = bpt_values[source_ids] != ""
            valid_ids = source_ids[valid]
            missing_ids = source_ids[~valid]
            order = np.argsort(bpt_values[valid_ids], kind="stable")
            ordered_ids = valid_ids[order]
            if descending:
                ordered_ids = ordered_ids[::-1]
            source_ids = np.concatenate((ordered_ids, missing_ids))
            order = None
        elif sort == "redshift":
            valid = np.isfinite(redshifts[source_ids])
            valid_ids = source_ids[valid]
            missing_ids = source_ids[~valid]
            order = np.argsort(redshifts[valid_ids], kind="stable")
            ordered_ids = valid_ids[order]
            if descending:
                ordered_ids = ordered_ids[::-1]
            source_ids = np.concatenate((ordered_ids, missing_ids))
            order = None
        elif sort == "wedge":
            order = np.argsort(wedge_values[source_ids], kind="stable")
        elif sort == "line":
            order = np.argsort(line_values[source_ids], kind="stable")
        else:
            order = np.argsort(nbursts_values[source_ids], kind="stable")
        if order is not None:
            source_ids = source_ids[order]
            if descending:
                source_ids = source_ids[::-1]
        start = (page - 1) * page_size
        page_ids = source_ids[start:start + page_size]
        fits_by_name = get_fit_sources()
        rows = [{
            "id": int(source_id),
            "name": _cache["names"][source_id],
            "ra": float(table["ra"][source_id]),
            "dec": float(table["dec"][source_id]),
            "luminosity": float(luminosities[source_id]) if math.isfinite(luminosities[source_id]) else None,
            "redshift": float(redshifts[source_id]) if math.isfinite(redshifts[source_id]) else None,
            "bpt": bpt_values[source_id] or None,
            "wedge": bool(wedge_values[source_id]),
            "line": bool(line_values[source_id]),
            "has_fit": fits_by_name.get(_cache["names"][source_id], (False, None, None, False, None))[0],
            "has_nbursts": bool(nbursts_values[source_id]),
        } for source_id in page_ids]
    else:
        rows = []

    pages = max(1, math.ceil(total / page_size))
    query_args = {
        "q": query, "lum_min": min_text, "lum_max": max_text,
        "redshift_min": redshift_min_text, "redshift_max": redshift_max_text, "sort": sort,
        "dir": "desc" if descending else "asc", "bpt": bpt_filter,
        "wedge": wedge_filter, "line": line_filter, "nbursts": nbursts_filter,
    }
    return render_template(
        "source_search.html", rows=rows, total=total, page=page, pages=pages, bpt_classes=bpt_classes,
        query=query, lum_min=min_text, lum_max=max_text, redshift_min=redshift_min_text,
        redshift_max=redshift_max_text, sort=sort, error=error,
        query_args=query_args, descending=descending, bpt_filter=bpt_filter,
        wedge_filter=wedge_filter, line_filter=line_filter, nbursts_filter=nbursts_filter,
    )


@app.errorhandler(404)
def not_found(_):
    return render_template("notfound.html"), 404


@app.route("/")
def home():
    return render_template("home.html")


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/skyviewer")
def skyviewer():
    return render_template("skyviewer.html", signed_in="imbh_uid" in session)

@app.route("/about/credits")
def credits(): 
    return render_template("about/credits.html")
@app.route("/about/team")
def team(): 
    return render_template("about/our_team.html")
@app.route("/about/users")
def users(): 
    return render_template("about/our_users.html")
@app.route("/behind_the_scenes/analysis")
def analysis(): 
    return render_template("behind_the_scenes/analysis.html")
@app.route("/behind_the_scenes/processing")
def processing(): 
    return render_template("behind_the_scenes/processing.html")
@app.route("/data_access/download")
@login_required
def download():
    with fits.open(DATA_FILE, memmap=True) as hdul:
        source_count = len(hdul[1].data)
    fit_count = 0
    if SPECTRAL_DB.exists():
        connection = _spectral_connection()
        try:
            fit_count = connection.execute(
                "SELECT COUNT(*) FROM spectral_fits"
            ).fetchone()[0]
        finally:
            connection.close()
    return render_template(
        "data_download.html",
        source_count=source_count,
        fit_count=fit_count,
        has_spectral_db=SPECTRAL_DB.exists(),
    )


@app.route("/data_access/download/catalog")
@login_required
def download_catalog():
    return send_file(DATA_FILE, as_attachment=True, download_name="CSC_AGN_prepared.fits")


@app.route("/data_access/download/spectral-fits")
@login_required
def download_spectral_fits():
    if not SPECTRAL_DB.exists():
        abort(503, description="The spectral-fit supplement has not been built on this server.")
    return send_file(
        SPECTRAL_DB,
        as_attachment=True,
        download_name="CSC_AGN_spectral_fits.sqlite",
        mimetype="application/vnd.sqlite3",
    )


@app.route("/data_access/download/catalog.csv")
@login_required
def download_catalog_csv():
    if not SPECTRAL_DB.exists():
        abort(503, description="The spectral-fit supplement has not been built on this server.")

    def generate():
        connection = _spectral_connection()
        try:
            fit_rows = connection.execute(
                "SELECT source_name, bpt_class, has_nbursts, nbursts_file, fit_source "
                "FROM spectral_fits"
            ).fetchall()
        finally:
            connection.close()
        fit_by_name = {
            name: (bpt, bool(has_nbursts), nbursts_file, fit_source)
            for name, bpt, has_nbursts, nbursts_file, fit_source in fit_rows
        }

        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        with fits.open(DATA_FILE, memmap=True) as hdul:
            table = hdul[1].data
            columns = list(hdul[1].columns.names)
            header = columns + [
                "BPT_CLASS", "has_spectral_fit", "has_NBURSTS_file",
                "NBURSTS_file", "spectral_fit_source",
            ]
            writer.writerow(header)
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

            for row in table:
                name = clean_name(row["name"])
                bpt, has_nbursts, nbursts_file, fit_source = fit_by_name.get(
                    name, (None, False, None, None)
                )
                values = []
                for value in row:
                    if value is np.ma.masked or value is None:
                        values.append("")
                    elif isinstance(value, np.ndarray):
                        values.append(json.dumps(value.tolist(), ensure_ascii=False))
                    else:
                        clean = jsonable(value)
                        values.append("" if clean is None else clean)
                writer.writerow(values + [
                    bpt or "", "True" if fit_source else "False",
                    "True" if has_nbursts else "False", nbursts_file or "", fit_source or "",
                ])
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)

    return Response(
        stream_with_context(generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="CSC_AGN_catalog.csv"'},
    )
@app.route("/data_access/organization")
def organization(): 
    return render_template("data_access/organization.html")
@app.route("/data_access/overview")
def overview(): 
    return render_template("data_access/overview.html")
@app.route('/contact')
def contact(): 
    return render_template('contact.html')


@app.route("/api/data")
def api_data():
    response = jsonify(read_data())
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    app.run(debug=True, port=5002)