from pathlib import Path
import csv
import gzip
import io
import math
import json
import logging
import os
import sqlite3
import tempfile
from functools import lru_cache, wraps

import numpy as np
from astropy.io import fits
from astropy.table import Table
from ecsc.common import DATA as ECSC_DATA_DIR
from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request, send_file,
    session, stream_with_context, url_for,
)
import gdown
from catalog_column_metadata import unit_for_column
from ecsc import init_ecsc
from ecsc.views import must_change_password
from ecsc.common import DATA as ECSC_DATA_DIR, USERS_DB
from us_regions import us_region
app = Flask(__name__)

INSTITUTION_LOCATIONS_FILE = ECSC_DATA_DIR / "institution_locations.json"

# ECSC account portal (see ecsc/ and INTEGRATION.md).
init_ecsc(app)

@app.before_request
def migrate_legacy_portal_session():
    for old_key, new_key in (
        ("imbh_uid", "ecsc_uid"),
        ("imbh_email", "ecsc_email"),
        ("imbh_csrf", "ecsc_csrf"),
    ):
        if old_key in session:
            session.setdefault(new_key, session[old_key])
            session.pop(old_key, None)


@app.route("/imbh", defaults={"legacy_path": ""})
@app.route("/imbh/<path:legacy_path>")
def legacy_portal_redirect(legacy_path):
    destination = "/ecsc/" + legacy_path
    if request.query_string:
        destination += "?" + request.query_string.decode("latin-1")
    return redirect(destination, code=302)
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
    "CSC_AGN_DATA_FILE", DATA_DIR / "Multiwave_10_30.fits"
))
MASTER_SOURCES_FILE = Path(__file__).parent / "data" / "master_level_sources.tsv"
SPECTRAL_DB = Path(os.environ.get(
    "CSC_AGN_SPECTRAL_DB",
    DATA_DIR / "CSC_AGN_spectral_fits.sqlite",
))
SPECTRAL_FITS_FILE = Path(os.environ.get(
    "CSC_AGN_SPECTRAL_FITS",
    DATA_DIR / "eCSC_spectral_information.fits",
))
NBURSTS_ARCHIVE = Path(os.environ.get(
    "CSC_AGN_NBURSTS_ARCHIVE",
    ECSC_DATA_DIR / "release" / "nbursts_spectra.zip",
))
NBURSTS_SPECTRA_DIRS = tuple(
    Path(path)
    for path in dict.fromkeys((
        os.environ.get("ECSC_NBURSTS_SPECTRA_DIR", ""),
        ECSC_DATA_DIR / "spectra",
        Path(__file__).parent / "ecsc" / "data" / "spectra",
        DATA_DIR / "release" / "spectra",
        DATA_DIR / "spectra",
    ))
    if path
)
DRIVE_FILE_ID = "1lszZgVoO0X01oQq7IXQItBTqXD6U8aE8"
R2_BUCKET = os.environ.get("R2_BUCKET")
R2_CATALOG_KEY = os.environ.get("R2_CATALOG_KEY", "CSC_AGN_prepared.fits")
R2_SPECTRAL_DB_KEY = os.environ.get(
    "R2_SPECTRAL_DB_KEY", "CSC_AGN_spectral_fits.sqlite"
)
R2_SPECTRAL_FITS_KEY = os.environ.get(
    "R2_SPECTRAL_FITS_KEY", "eCSC_spectral_information.fits"
)
_r2_client_instance = None

# Boolean-like flag columns that can be overplotted in the viewer
FLAGS = ["IR_AGN_wedge", "IR_AGN_line", "Xray_AGN"]

# Extra columns shown in the info panel when a source is clicked.
# Add column names from your FITS table here, e.g. ["z", "log_Lx", "class"]
EXTRA_COLUMNS = []


# How each flag is labelled and coloured (keep in step with skyviewer.html)
FLAG_INFO = {
    "IR_AGN_wedge": ("IR AGN (Mateos+2012)", "#d94848"),
    "IR_AGN_line": ("IR AGN (Assef+2013)", "#d94848"),
    "Xray_AGN": ("X-ray AGN (Fabianno+1989)", "#2878d0"),
}
OPTICAL_AGN_FLAG = ("Optical AGN (Baldwin+1981)", "#27965a")

def ensure_data():
    """Make the catalog files available locally before serving requests."""
    if STORAGE_BACKEND == "r2":
        _ensure_r2_file(R2_CATALOG_KEY, DATA_FILE)
        _ensure_r2_file(R2_SPECTRAL_DB_KEY, SPECTRAL_DB)
        _ensure_r2_file(R2_SPECTRAL_FITS_KEY, SPECTRAL_FITS_FILE)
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
        elif destination == SPECTRAL_FITS_FILE:
            with fits.open(temporary_path, memmap=True) as hdul:
                table_hdu = next(
                    (
                        hdu for hdu in hdul
                        if getattr(hdu, "data", None) is not None
                        and getattr(hdu, "columns", None) is not None
                    ),
                    None,
                )
                columns = (
                    {column.lower() for column in table_hdu.columns.names}
                    if table_hdu is not None
                    else set()
                )
                required_columns = {"csc_id", "nbursts_file"}
                if not required_columns.issubset(columns):
                    raise RuntimeError(
                        f"Cloudflare R2 object '{object_key}' is not a valid "
                        "eCSC spectral-information FITS catalog."
                    )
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


CATALOG_MATCH_COLUMNS = {
    "sdss": (
        "SDSS_SPECOBJID", "SDSS_BESTOBJID", "SDSS_FLUXOBJID",
        "SDSS_ID", "SDSS_CSC_match_name",
    ),
    "desi": ("DESI_ID",),
    "panstarrs": ("PS_objID",),
    "legacy": ("LEG_ls_id_dr11",),
    "wise": ("WISE_source_id",),
    "agndb": ("AGNDB_AGN-DB_ID",),
}

DETECTED_CATALOGS = {
    "optical": (
        ("sdss", "SDSS"),
        ("desi", "DESI"),
        ("panstarrs", "Pan-STARRS"),
        
    ),
    "ir": (("wise", "WISE"),),
    "multiwavelength": (("agndb", "AGN-DB"),("legacy", "Legacy Survey"),),
    
}
OPTICAL_PHOTOMETRY_CATALOGS = DETECTED_CATALOGS["optical"]
INFRARED_PHOTOMETRY_CATALOGS = (
    ("wise", "WISE"),
    ("legacy", "Legacy Survey (IR bands)"),
)


def _has_catalog_value(value):
    if value is np.ma.masked or value is None:
        return False
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        value = value.strip()
        if not value or value.lower() in {"nan", "none", "null", "--", "-99"}:
            return False
        try:
            numeric = float(value)
        except ValueError:
            return True
        return math.isfinite(numeric) and numeric not in {0, -99}
    if isinstance(value, (np.floating, float, np.integer, int)):
        numeric = float(value)
        return math.isfinite(numeric) and numeric not in {0, -99}
    return bool(value)


def _catalog_values_present(values):
    array = np.ma.asarray(values)
    data = np.asarray(array.data if np.ma.isMaskedArray(array) else array)
    present = ~np.ma.getmaskarray(array)
    if data.dtype.kind in "biufc":
        numeric = data.astype(float, copy=False)
        return present & np.isfinite(numeric) & (numeric != 0) & (numeric != -99)
    if data.dtype.kind in "SU":
        strings = np.char.lower(np.char.strip(data.astype("U")))
        missing = np.isin(strings, ("", "0", "-99", "nan", "none", "null", "--"))
        try:
            numeric = strings.astype(float)
        except ValueError:
            return present & ~missing
        return present & np.isfinite(numeric) & (numeric != 0) & (numeric != -99)
    return present & np.fromiter(
        (_has_catalog_value(value) for value in data),
        dtype=bool,
        count=data.size,
    )


def _catalog_match_arrays(data, lookup):
    row_count = len(data)
    matches = {}
    for catalog, candidate_names in CATALOG_MATCH_COLUMNS.items():
        found = np.zeros(row_count, dtype=bool)
        for name in candidate_names:
            column = lookup.get(name.lower())
            if column is not None:
                found |= _catalog_values_present(data[column])
        matches[catalog] = found

    redshift_column = lookup.get("rec_z")
    if redshift_column is None:
        matches["spectroscopic_redshift"] = np.zeros(row_count, dtype=bool)
    else:
        values = np.ma.asarray(data[redshift_column])
        numeric = np.asarray(values.filled(np.nan), dtype=float)
        matches["spectroscopic_redshift"] = (
            ~np.ma.getmaskarray(values)
            & np.isfinite(numeric)
            & (numeric != -99)
        )
    return matches


def catalog_match_flags(row, lookup):
    flags = {}
    for catalog, candidate_names in CATALOG_MATCH_COLUMNS.items():
        columns = [lookup[name.lower()] for name in candidate_names if name.lower() in lookup]
        flags[catalog] = any(_has_catalog_value(row[column]) for column in columns)
    redshift_column = lookup.get("rec_z")
    redshift = row[redshift_column] if redshift_column else None
    if redshift is np.ma.masked or redshift is None:
        flags["spectroscopic_redshift"] = False
    else:
        try:
            numeric_redshift = float(redshift)
        except (TypeError, ValueError):
            flags["spectroscopic_redshift"] = False
        else:
            flags["spectroscopic_redshift"] = math.isfinite(numeric_redshift) and numeric_redshift != -99
    return flags


@lru_cache(maxsize=2)
def _read_spectral_fit_availability(path_string, modified_ns):
    names = set()
    fitted_names = set()
    source_rows = {}
    with fits.open(Path(path_string), memmap=True) as hdul:
        table_hdu_index = next(
            (index for index, hdu in enumerate(hdul)
             if getattr(hdu, "data", None) is not None and
             getattr(hdu, "columns", None) is not None),
            None,
        )
        if table_hdu_index is None:
            raise ValueError(f"{SPECTRAL_FITS_FILE} has no source table.")
        table_hdu = hdul[table_hdu_index]
        lookup = {name.lower(): name for name in table_hdu.columns.names}
        source_column = lookup.get("csc_id")
        if source_column is None:
            raise ValueError(f"{SPECTRAL_FITS_FILE} must include a CSC_ID column.")
        nbursts_column = lookup.get("nbursts_file")
        if nbursts_column is None:
            raise ValueError(f"{SPECTRAL_FITS_FILE} must include a NBURSTS_file column.")
        for row_index, row in enumerate(table_hdu.data):
            name = clean_name(row[source_column]).lower()
            if not name:
                continue
            if name in source_rows:
                raise ValueError(
                    f"{SPECTRAL_FITS_FILE} contains duplicate CSC_ID values."
                )
            source_rows[name] = row_index
            names.add(name)
            if _has_catalog_value(row[nbursts_column]):
                fitted_names.add(name)
    return (
        frozenset(names),
        frozenset(fitted_names),
        source_rows,
        table_hdu_index,
    )


def get_spectral_fit_availability():
    if not SPECTRAL_FITS_FILE.is_file():
        return frozenset(), frozenset()
    return _read_spectral_fit_availability(
        str(SPECTRAL_FITS_FILE),
        SPECTRAL_FITS_FILE.stat().st_mtime_ns,
    )[:2]


def get_spectral_information(source_name):
    """Return one source's row from eCSC_spectral_information.fits, if present."""
    if not SPECTRAL_FITS_FILE.is_file():
        return None
    catalog = _read_spectral_fit_availability(
        str(SPECTRAL_FITS_FILE),
        SPECTRAL_FITS_FILE.stat().st_mtime_ns,
    )
    row_index = catalog[2].get(source_name.strip().lower())
    if row_index is None:
        return None
    with fits.open(SPECTRAL_FITS_FILE, memmap=True) as hdul:
        table_hdu = hdul[catalog[3]]
        row = table_hdu.data[row_index]
        return {
            column: jsonable(row[column])
            for column in table_hdu.columns.names
        }


def get_spectral_fit_names():
    return get_spectral_fit_availability()[0]

PUBLIC_FLAGS = {"IR_AGN_wedge", "IR_AGN_line", "Xray_AGN"}


def read_data():
    signed_in = "ecsc_uid" in session
    fit_sources = get_fit_sources()
    records = []
    with fits.open(DATA_FILE, memmap=True) as hdul:
        data = hdul[1].data
        lookup = {name.lower(): name for name in data.dtype.names}
        ra_col, dec_col = lookup["ra"], lookup["dec"]
        name_col = lookup["name"]
        flag_cols = {}
        for flag in FLAGS:
            col = lookup.get(flag.lower())
            if col is None:
                logging.warning(
                    "Column '%s' not found in %s; treating as False",
                    flag, DATA_FILE.name,
                )
            flag_cols[flag] = col

        extra_cols = []
        for name in EXTRA_COLUMNS:
            col = lookup.get(name.lower())
            if col is None:
                logging.warning("Extra column '%s' not found in %s", name, DATA_FILE.name)
            else:
                extra_cols.append((name, col))
        match_lookup = {
            key: value for key, value in lookup.items()
            if key in {name.lower() for names in CATALOG_MATCH_COLUMNS.values() for name in names}
            or key == "rec_z"
        }
        catalog_matches = _catalog_match_arrays(data, match_lookup)
        spectral_fit_names = get_spectral_fit_names()

        for source_id, (ra_value, dec_value) in enumerate(zip(data[ra_col], data[dec_col])):
            ra, dec = float(ra_value), float(dec_value)
            if not (math.isfinite(ra) and math.isfinite(dec)):
                continue
            record = {"id": source_id, "RA": ra, "DEC": dec}
            name = clean_name(data[name_col][source_id])
            fit = fit_sources.get(name, (False, None, None, False, None))
            record["bpt_class"] = fit[2]
            record["has_spectral_fit_catalog"] = name.lower() in spectral_fit_names
            record["catalog_matches"] = {
                catalog: bool(values[source_id])
                for catalog, values in catalog_matches.items()
            }
            for flag in PUBLIC_FLAGS:
                col = flag_cols.get(flag)
                record[flag] = to_bool(data[col][source_id]) if col else False
            if signed_in:
                record["name"] = name
                record["has_fit"], record["spectral_fit_source"] = fit[:2]
                for label, col in extra_cols:
                    record[label] = jsonable(data[col][source_id])
                for flag, col in flag_cols.items():
                    if flag not in PUBLIC_FLAGS:
                        record[flag] = to_bool(data[col][source_id]) if col else False
            records.append(record)
    return records

def _master_coordinate(value, right_ascension):
    parts = value.strip().split()
    if len(parts) == 1:
        return float(parts[0])
    if len(parts) != 3:
        raise ValueError(f"Invalid coordinate in {MASTER_SOURCES_FILE}: {value!r}")
    sign = -1 if parts[0].startswith("-") else 1
    degrees = abs(float(parts[0])) + float(parts[1]) / 60 + float(parts[2]) / 3600
    return sign * degrees * (15 if right_ascension else 1)


@lru_cache(maxsize=2)
def _read_master_sources(mtime_ns):
    records = []
    with MASTER_SOURCES_FILE.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(
            (line for line in stream if not line.startswith("#")),
            delimiter="\t",
        )
        required = {"name", "ra", "dec"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(
                f"{MASTER_SOURCES_FILE} must include name, ra, and dec columns."
            )
        for source_id, row in enumerate(reader):
            name = (row.get("name") or "").strip()
            ra = _master_coordinate(row.get("ra") or "", right_ascension=True)
            dec = _master_coordinate(row.get("dec") or "", right_ascension=False)
            if not name or not (math.isfinite(ra) and math.isfinite(dec)):
                raise ValueError(
                    f"Invalid master-source row {source_id + 1} in {MASTER_SOURCES_FILE}."
                )
            if not 0 <= ra < 360 or not -90 <= dec <= 90:
                raise ValueError(
                    f"Out-of-range coordinates in master-source row {source_id + 1}."
                )
            records.append((source_id, name, ra, dec))
    return tuple(records)


def get_master_sources():
    if not MASTER_SOURCES_FILE.is_file():
        raise FileNotFoundError(
            f"Master-level source catalog is missing: {MASTER_SOURCES_FILE}"
        )
    return _read_master_sources(MASTER_SOURCES_FILE.stat().st_mtime_ns)

def read_master_source_data():
    signed_in = "ecsc_uid" in session
    master_sources = get_master_sources()
    _, index = get_table()
    records = []
    for master_id, name, ra, dec in master_sources:
        source_id = index.get(name.lower())
        record = {"id": master_id, "RA": ra, "DEC": dec}
        if source_id is not None:
            record["source_id"] = source_id
        elif signed_in:
            record["name"] = name
        records.append(record)
    return records


def read_homepage_source_data():
    if not SPECTRAL_DB.is_file():
        raise FileNotFoundError(
            f"Spectral-fit supplement is missing: {SPECTRAL_DB}"
        )
    prepared = read_data()
    master = read_master_source_data()
    return {"master": master, "prepared": prepared}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "ecsc_uid" not in session:
            return redirect(url_for("ecsc.login", next=request.full_path))
        if must_change_password(session["ecsc_uid"]):
            return redirect(url_for("ecsc.change_password"))
        return view(*args, **kwargs)
    return wrapped

def _safe_back(url):
    # Only allow local links back to the search page (blocks external or odd URLs)
    if url and url.startswith("/sources") and "//" not in url and "\\" not in url:
        return url
    return None

@app.context_processor
def inject_back_url():
    return {"back_url": _safe_back(request.args.get("back"))}
# ---------- single-source pages ----------

_cache = {
    "mtime": None, "table": None, "index": None, "names": None,
    "luminosities": None, "redshifts": None,
    "numeric_columns": None, "type1_candidates": None, "xray_agn": None,
}
_fit_cache = {"mtime": None, "sources": None, "missing_logged": False}
_search_fit_cache = {"mtime": None, "bpt": None, "nbursts": None, "classes": None}
_catalog_match_cache = {"mtime": None, "matches": {}}
_api_data_cache = {
    "key": None, "records": None, "geometry": None,
    "body": None, "gzip_body": None,
}
_name_search_cache = {"names": None, "folded": None}
MAX_CONE_RADIUS_DEG = 180.0   # keep >= the client's MAX_VIEW_RADIUS * LOAD_PADDING


def format_catalog_bound(value):
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    return f"{float(value):.10g}"


@lru_cache(maxsize=2)
def _catalog_column_info(mtime_ns):
    columns = []
    with fits.open(DATA_FILE, memmap=True) as hdus:
        table_hdu = hdus[1]
        for column in table_hdu.columns:
            values = table_hdu.data[column.name]
            lower = upper = "Not applicable"
            numeric = values.ndim == 1 and values.dtype.kind in "iuf"
            if numeric:
                finite_values = values[np.isfinite(values)]
                if finite_values.size:
                    lower = format_catalog_bound(finite_values.min())
                    upper = format_catalog_bound(finite_values.max())
                else:
                    lower = upper = "No finite values"
            columns.append({
                "name": column.name,
                "unit": unit_for_column(column.name, column.unit, numeric),
                "lower": lower,
                "upper": upper,
            })
    return columns


def get_catalog_column_info():
    return _catalog_column_info(DATA_FILE.stat().st_mtime_ns)
@lru_cache(maxsize=2)
def _spectral_column_info(mtime_ns):
    columns = []
    with fits.open(SPECTRAL_FITS_FILE, memmap=True) as hdus:
        table_hdu = next(
            (hdu for hdu in hdus
             if getattr(hdu, "data", None) is not None
             and getattr(hdu, "columns", None) is not None),
            None,
        )
        if table_hdu is None:
            return columns
        for column in table_hdu.columns:
            values = table_hdu.data[column.name]
            lower = upper = "Not applicable"
            numeric = values.ndim == 1 and values.dtype.kind in "iuf"
            if numeric:
                finite_values = values[np.isfinite(values)]
                if finite_values.size:
                    lower = format_catalog_bound(finite_values.min())
                    upper = format_catalog_bound(finite_values.max())
                else:
                    lower = upper = "No finite values"
            columns.append({
                "name": column.name,
                "unit": unit_for_column(column.name, column.unit, numeric),
                "lower": lower,
                "upper": upper,
            })
    return columns


def get_spectral_column_info():
    if not SPECTRAL_FITS_FILE.is_file():
        return []
    return _spectral_column_info(SPECTRAL_FITS_FILE.stat().st_mtime_ns)

def _spectral_connection():
    return sqlite3.connect(f"{SPECTRAL_DB.resolve().as_uri()}?mode=ro", uri=True)


def _nbursts_spectrum_path(filename):
    if not filename or Path(filename).name != filename or not filename.lower().endswith(".fits"):
        return None
    for directory in NBURSTS_SPECTRA_DIRS:
        root = directory.resolve()
        candidate = root / filename
        if candidate.is_file() and candidate.resolve().parent == root:
            return candidate
    return None


def _spectrum_array(values):
    return [
        float(value) if math.isfinite(float(value)) else None
        for value in np.asarray(values, dtype=float).ravel()
    ]


def _fit_has_component(fit_data, flag, width, suffix):
    normalized = {field.lower(): value for field, value in fit_data.items()}
    flag = flag.lower()
    width = width.lower()
    suffix = suffix.lower()

    def has_width():
        try:
            component_width = float(normalized[width])
        except (KeyError, TypeError, ValueError):
            return False
        return math.isfinite(component_width) and component_width > 0

    return (
        to_bool(normalized.get(flag))
        or has_width()
        or any(
            field.lower().endswith(suffix)
            and not field.upper().startswith(("E_", "FWHM_"))
            and value is not None
            for field, value in fit_data.items()
        )
    )


def _fit_component_labels(source_name):
    fit_data = get_spectral_information(source_name)
    if fit_data is None:
        connection = _spectral_connection()
        try:
            row = connection.execute(
                "SELECT data_json FROM spectral_fits WHERE source_name=?",
                (source_name,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return {}
        fit_data = json.loads(row[0])

    has_outflow = _fit_has_component(fit_data, "OUTFLOW", "FWHM_OUT", "_OUT")
    has_broad = _fit_has_component(fit_data, "BROAD", "FWHM_BL", "_BL")
    labels = {0: "Stellar continuum", 1: "NL"}
    if has_outflow:
        labels[2] = "Outflow"
    if has_broad:
        labels[3 if has_outflow else 2] = "Broad"
    return labels


def _load_nbursts_spectrum(path, source_name, component_labels):
    with fits.open(path, memmap=True) as hdus:
        if "SPECTRUM" not in hdus or hdus["SPECTRUM"].data is None:
            raise ValueError(f"{path.name} has no SPECTRUM table.")
        table = hdus["SPECTRUM"]
        if len(table.data) == 0:
            raise ValueError(f"{path.name} has an empty SPECTRUM table.")
        row = table.data[0]
        wave = np.asarray(row["WAVE"], dtype=float).ravel()
        flux = np.asarray(row["FLUX"], dtype=float).ravel()
        if not (len(wave) == len(flux) and len(wave)):
            raise ValueError(f"{path.name} has incompatible wavelength and flux arrays.")

        components = []
        if "FIT_COMP" in table.columns.names:
            if "COMP_LOSVDID" not in table.columns.names:
                raise ValueError(f"{path.name} has fit components without LOSVD IDs.")
            values = np.asarray(row["FIT_COMP"], dtype=float)
            ids = np.asarray(row["COMP_LOSVDID"], dtype=float).ravel()
            if values.ndim != 2 or not ids.size:
                raise ValueError(f"{path.name} has invalid fit-component arrays.")
            if values.shape[0] == len(ids):
                component_arrays = values
            elif values.shape[1] == len(ids):
                component_arrays = values.T
            else:
                raise ValueError(f"{path.name} fit components do not match their LOSVD IDs.")
            if any(len(component) != len(wave) for component in component_arrays):
                raise ValueError(f"{path.name} fit components do not match its wavelength array.")
            components = [
                {
                    "id": int(component_id),
                    "label": component_labels.get(int(component_id), f"LOSVD {int(component_id)}"),
                    "values": _spectrum_array(component),
                }
                for component_id, component in zip(ids, component_arrays)
                if math.isfinite(float(component_id))
            ]

        redshift = hdus[0].header.get("Z", table.header.get("Z"))
        try:
            redshift = float(redshift)
        except (TypeError, ValueError):
            redshift = None
        if redshift is not None and not math.isfinite(redshift):
            redshift = None

        return {
            "name": source_name,
            "wave": _spectrum_array(wave),
            "flux": _spectrum_array(flux),
            "err": _spectrum_array(row["ERROR"]) if "ERROR" in table.columns.names else None,
            "model": _spectrum_array(row["FIT"]) if "FIT" in table.columns.names else None,
            "additive_continuum": (
                _spectrum_array(row["ADD_CONT"])
                if "ADD_CONT" in table.columns.names
                else None
            ),
            "components": components,
            "z": redshift,
            "wave_unit": "Angstrom",
        }


def get_fit_sources():
    """Return source -> (has_fit, fit source), refreshing when the supplement changes."""
    if not SPECTRAL_DB.exists():
        if not _fit_cache["missing_logged"]:
            logging.warning(
                "Spectral-fit supplement %s is missing; run python -m ecsc.prepare_main_catalog "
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
        numeric_columns = [
            column for column in table.colnames
            if column.lower() != "name"
            and np.issubdtype(table[column].dtype, np.number)
            and not np.issubdtype(table[column].dtype, np.bool_)
            and np.asarray(table[column]).ndim == 1
        ]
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
        xray_agn = np.fromiter(
            (to_bool(value) for value in table[lookup["xray_agn"]]),
            dtype=bool, count=len(table),
        ) if "xray_agn" in lookup else np.zeros(len(table), dtype=bool)
        type1_col = lookup.get("type1_candidate")
        type1_candidates = np.fromiter(
            (to_bool(value) for value in table[type1_col]),
            dtype=bool, count=len(table),
        ) if type1_col else np.zeros(len(table), dtype=bool)
        _cache.update(
            mtime=mtime, table=table, index=index, names=names, luminosities=luminosities,
            redshifts=redshifts,
            numeric_columns=numeric_columns,
            ir_wedge=ir_wedge, ir_line=ir_line, xray_agn=xray_agn,
            type1_candidates=type1_candidates,
        )
    return _cache["table"], _cache["index"]

@app.get("/api/search")
def api_search():
    if "ecsc_uid" not in session:
        return jsonify(error="Sign in to search source names."), 401
    query = request.args.get("q", "").strip().casefold()
    limit = max(1, min(request.args.get("limit", 25, type=int), 100))
    if not query:
        return jsonify([])

    table, _ = get_table()
    names = _cache["names"]
    if _name_search_cache["names"] is not names:
        _name_search_cache.update(names=names, folded=[n.casefold() for n in names])

    exact, prefix, inside = [], [], []
    for i, folded in enumerate(_name_search_cache["folded"]):
        if folded == query:
            exact.append(i)
        elif folded.startswith(query):
            prefix.append(i)
        elif query in folded and len(inside) < limit:
            inside.append(i)

    ra, dec = table["ra"], table["dec"]
    return jsonify([
        {"id": i, "name": names[i], "ra": float(ra[i]), "dec": float(dec[i])}
        for i in (exact + prefix + inside)[:limit]
    ])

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


def source_photometry_sections(row, catalogs, matches, band):
    sections = []
    for key, label in catalogs:
        columns = []
        for column in row.colnames:
            name = column.lower()
            if key == "sdss":
                include = (
                    name.startswith("sdss_")
                    and "ivar" not in name
                    and any(token in name for token in ("spectroflux", "calibflux", "mag"))
                )
            elif key == "desi":
                include = name.startswith("desi_") and any(
                    token in name for token in ("_flux_", "_mag_")
                ) and "ivar" not in name
            elif key == "panstarrs":
                include = name.startswith("ps_") and "mag" in name
            elif key == "legacy":
                flux_bands = {"g", "r", "i", "z"} if band == "optical" else {
                    "w1", "w2", "w3", "w4",
                }
                include = (
                    name.startswith("leg_dered_flux_")
                    and name.rsplit("_", 1)[-1] in flux_bands
                )
            elif key == "wise":
                include = name.startswith("wise_") and any(
                    token in name
                    for token in ("mpro", "msigmpro", "w1_w2", "_m_2mass", "_msig_2mass")
                )
            else:
                include = False
            if not include:
                continue
            value = display_value(column, row[column])
            if value in {"", "\u2014"}:
                continue
            unit = unit_for_column(column, None, True)
            if unit in {"--", "Not specified (review)"}:
                unit = ""
            columns.append({
                "name": column,
                "value": value,
                "unit": unit,
            })
        sections.append({
            "name": label,
            "detected": matches.get(key, False),
            "columns": columns,
        })
    return sections


def get_catalog_match_values(table, catalog):
    """Return a cached per-source match array for one supported catalog."""
    mtime = _cache["mtime"]
    if _catalog_match_cache["mtime"] != mtime:
        _catalog_match_cache.update(mtime=mtime, matches={})
    if catalog not in _catalog_match_cache["matches"]:
        lookup = {column.lower(): column for column in table.colnames}
        matches = np.zeros(len(table), dtype=bool)
        for name in CATALOG_MATCH_COLUMNS[catalog]:
            column = lookup.get(name.lower())
            if column is not None:
                matches |= _catalog_values_present(table[column])
        _catalog_match_cache["matches"][catalog] = matches
    return _catalog_match_cache["matches"][catalog]


def longform_field_groups(advanced_bounds, catalog_columns):
    group_names = (
        "Chandra", "WISE", "AGNDB", "SDSS", "DESI", "Legacy Survey", "PanSTARRS"
    )
    subgroup_names = {
        "Chandra": (
            "Positional information", "Photometric information",
            "Spectroscopic information", "Variability information",
            "Other Chandra information",
        ),
        "WISE": ("Positional information", "Photometric information", "Other WISE information"),
        "AGNDB": ("Positional information", "Other AGNDB information"),
        "SDSS": (
            "Positional information", "Photometric information",
            "Spectroscopic information", "Other SDSS information",
        ),
        "DESI": (
            "Positional information", "Photometric information",
            "Spectroscopic information", "Other DESI information",
        ),
        "Legacy Survey": (
            "Positional information", "Photometric information",
            "Other Legacy Survey information",
        ),
        "PanSTARRS": ("Positional information", "Photometric information"),
    }
    groups = {
        name: {
            subgroup: {"bounds": [], "columns": []}
            for subgroup in subgroup_names[name]
        }
        for name in group_names
    }
    bounds_by_column = {bound["column"]: bound for bound in advanced_bounds}

    def location(column):
        upper = column.upper()
        if upper.startswith("WISE_"):
            return "WISE", upper.removeprefix("WISE_"), False
        if upper.startswith("AGNDB_"):
            return "AGNDB", upper.removeprefix("AGNDB_"), False
        if upper.startswith("SDSS_"):
            return "SDSS", upper.removeprefix("SDSS_"), False
        if upper.startswith("DESI_"):
            return "DESI", upper.removeprefix("DESI_"), False
        if upper.startswith("LEG_"):
            return "Legacy Survey", upper.removeprefix("LEG_"), True
        if upper.startswith("PS_"):
            return "PanSTARRS", upper.removeprefix("PS_"), False
        return "Chandra", upper, False

    def subgroup(group, field, legacy):
        if legacy:
            if field.startswith(("RA", "DEC", "GLON", "GLAT")):
                return "Positional information"
            if field.startswith((
                "GAIA_PHOT_", "DERED_FLUX_", "DERED_MAG_", "SNR_",
                "G_R", "R_I", "R_Z", "I_Z", "EBV",
            )):
                return "Photometric information"
            return "Other Legacy Survey information"

        if group == "Chandra":
            if field.startswith(("VAR_", "KS_", "KP_")) or field == "VAR_FLAG":
                return "Variability information"
            if field in {"RA", "DEC"} or field.startswith(("GAL_", "ERR_ELLIPSE_")):
                return "Positional information"
            if field.startswith(("FLUX_APER_", "HARD_")) or field == "SIGNIFICANCE":
                return "Photometric information"
            if field.startswith(("FLUX_", "POWLAW_", "BB_", "BREMS_", "APEC_")) or field in {
                "CSC_B_LUM", "REC_Z", "Z_SOURCE",
            }:
                return "Spectroscopic information"
            return "Other Chandra information"

        if group == "WISE":
            if field.startswith(("RA", "DEC", "GLON", "GLAT", "ELON", "ELAT", "PM", "SIGRA", "SIGDEC", "SIGRADE", "DIST", "SEP", "POS")):
                return "Positional information"
            if any(token in field for token in ("W1", "W2", "W3", "W4", "2MASS", "H_M_", "J_M_", "K_M_")):
                return "Photometric information"
            return "Other WISE information"

        if group == "AGNDB":
            return "Positional information" if field in {"RA", "DEC", "POS_ERROR"} else "Other AGNDB information"

        if group == "SDSS":
            if any(token in field for token in ("RA", "DEC", "PMRA", "PMDEC", "PARALLAX", "CSC_SEP")):
                return "Positional information"
            if field.endswith(("OBJID", "CATALOGID")) or field.startswith("OBJID_"):
                return "Other SDSS information"
            if (
                any(token in field for token in ("SPECOBJ", "CLASS", "SUBCLASS", "PLATE", "MJD", "VDISP", "SPECTROFLUX", "SN_MEDIAN", "WARNING", "EXPTIME"))
                or field in {"Z", "Z_ERR", "ZWARNING"}
                or field.startswith("Z_")
            ):
                return "Spectroscopic information"
            if any(token in field for token in ("FLUX", "MAG", "EBV", "WISE", "2MASS", "GAIA", "GLX_")):
                return "Photometric information"
            return "Other SDSS information"

        if group == "DESI":
            if field in {"RA", "DEC"}:
                return "Positional information"
            if any(token in field for token in ("Z", "SPECT", "DELTACHI2", "SURVEY", "PROGRAM")):
                return "Spectroscopic information"
            if any(token in field for token in ("FLUX", "MAG", "EBV")):
                return "Photometric information"
            return "Other DESI information"

        if group == "PanSTARRS":
            if field in {"RAMEAN", "DECMEAN"}:
                return "Positional information"
            return "Photometric information"

        if field in {"RAMEAN", "DECMEAN"}:
            return "Positional information"
        return "Other " + group + " information"

    for column in catalog_columns:
        group, field, legacy = location(column)
        section = groups[group][subgroup(group, field, legacy)]
        section["columns"].append(column)
        if column in bounds_by_column:
            section["bounds"].append(bounds_by_column[column])

    return [
        {
            "name": group,
            "sections": [
                {"name": name, **contents}
                for name, contents in groups[group].items()
                if contents["columns"]
            ],
        }
        for group in group_names
        if any(section["columns"] for section in groups[group].values())
    ]


DEFAULT_RESULT_COLUMNS = (
    "name", "ra", "dec", "Rec_Z", "CSC_b_lum",
)

RESULT_COLUMN_LABELS = {
    "name": "Name",
    "ra": "RA",
    "dec": "DEC",
    "CSC_b_lum": "$L_X$",
    "Rec_Z": "z",
    "BPT_CLASS": "BPT class",
    "IR_AGN_wedge": "IR AGN wedge",
    "IR_AGN_line": "IR AGN line",
    "has_spectral_fit": "Has spectral fit",
    "has_NBURSTS_file": "Has NBURSTS file",
    "NBURSTS_file": "NBURSTS file",
    "spectral_fit_source": "Spectral fit source",
}


def sexagesimal(ra, dec):
    h = ra / 15
    hh, mm = int(h), int((h - int(h)) * 60)
    ss = ((h - hh) * 60 - mm) * 60
    sign = "-" if dec < 0 else "+"
    d = abs(dec)
    dd, dm = int(d), int((d - int(d)) * 60)
    ds = ((d - dd) * 60 - dm) * 60
    return f"{hh:02d}:{mm:02d}:{ss:05.2f}", f"{sign}{dd:02d}:{dm:02d}:{ds:04.1f}"


def render_source_row(table, row, source_id):
    lookup = {c.lower(): c for c in table.colnames}
    ra, dec = float(row[lookup["ra"]]), float(row[lookup["dec"]])
    ra_hms, dec_dms = sexagesimal(ra, dec)

    source_name = clean_name(row[lookup["name"]])
    spectral_record = get_spectral_information(source_name)
    spectral_info = dict(spectral_record or {})
    supplementary_fit_columns = get_fit_data(source_name) or []
    spectral_lookup = {column.lower(): column for column in spectral_info}
    for column, value in supplementary_fit_columns:
        existing = spectral_lookup.get(column.lower())
        if existing is None or spectral_info[existing] in (None, ""):
            spectral_info[column] = value
            spectral_lookup[column.lower()] = column
    spectral_values = {
        column.lower(): value for column, value in spectral_info.items()
    }

    flags = []
    for key, (label, color) in FLAG_INFO.items():
        col = lookup.get(key.lower())
        flags.append({"label": label, "color": color, "set": bool(col and to_bool(row[col]))})

    bpt_class = spectral_values.get("bpt_class")
    if bpt_class not in (None, "", "\u2014"):
        label, color = OPTICAL_AGN_FLAG
        flags.append({
            "label": label,
            "color": color,
            "set": str(bpt_class).strip().upper() == "AGN",
        })

    classification_labels = {
        "AGN": "AGN",
        "STARFORMING": "Star-forming",
        "STAR-FORMING": "Star-forming",
        "COMPOSITE": "Composite",
        "LINER": "LINER",
    }
    bpt_label = classification_labels.get(
        str(bpt_class).strip().upper(), str(bpt_class).strip()
    ) if bpt_class not in (None, "", "\u2014") else None
    has_agn_flag = any(
        to_bool(row[lookup[key]])
        for key in ("xray_agn", "ir_agn_wedge", "ir_agn_line")
        if key in lookup
    )
    classification = bpt_label or ("AGN candidate" if has_agn_flag else "Not classified")
    general_info = [
        ("Chandra RA (deg)", display_value("ra", row[lookup["ra"]])),
        ("Chandra Dec (deg)", display_value("dec", row[lookup["dec"]])),
        ("Galactic longitude (deg)", display_value("gal_l", row[lookup["gal_l"]])
         if "gal_l" in lookup else "\u2014"),
        ("Galactic latitude (deg)", display_value("gal_b", row[lookup["gal_b"]])
         if "gal_b" in lookup else "\u2014"),
        ("Redshift", display_value("Rec_Z", row[lookup["rec_z"]])
         if "rec_z" in lookup else "\u2014"),
        ("Redshift source", display_value("z_source", row[lookup["z_source"]])
         if "z_source" in lookup else "\u2014"),
        ("Source classification", classification),
    ]

    catalog_matches = catalog_match_flags(row, lookup)
    optical_catalogs = source_photometry_sections(
        row, OPTICAL_PHOTOMETRY_CATALOGS, catalog_matches, "optical"
    )
    infrared_catalogs = source_photometry_sections(
        row, INFRARED_PHOTOMETRY_CATALOGS, catalog_matches, "infrared"
    )
    columns = [
        (column, display_value(column, row[column]))
        for column in table.colnames
    ]
    spectral_columns = [
        (column, display_value(column, value))
        for column, value in spectral_info.items()
        if column.lower() != "bpt_class"
    ]

    outflow_present = _fit_has_component(
        spectral_values, "OUTFLOW", "FWHM_OUT", "_OUT"
    )
    broad_present = _fit_has_component(
        spectral_values, "BROAD", "FWHM_BL", "_BL"
    )
    narrow_present = _fit_has_component(
        spectral_values, "NARROW", "FWHM_NL", "_NL"
    )
    spectrum_filename = spectral_values.get("nbursts_file")
    if spectrum_filename in (None, "", "\u2014"):
        spectrum_filename = None
    spectrum_file_available = (
        source_id is not None and
        _nbursts_spectrum_path(spectrum_filename) is not None
    )
    if spectrum_file_available:
        spectrum_message = ""
    elif source_id is None:
        spectrum_message = "We have no SDSS or DESI spectrum for this source."
    elif not SPECTRAL_FITS_FILE.is_file():
        spectrum_message = "Unable to access spectral information on this server"
    elif spectral_record is None:
        spectrum_message = "We have no SDSS or DESI spectrum for this source."
    elif spectrum_filename is None:
        spectrum_message = "A spectrum exists, but we were unable to fit it."
    else:
        spectrum_message = (
            f"The spectral catalog lists {spectrum_filename}, but that file is not "
            "available on this server. Install it in the configured NBURSTS spectra "
            "directory (ECSC_NBURSTS_SPECTRA_DIR)."
        )
    spectrum_diagnostics = [
        ("Narrow-line component", "Yes" if narrow_present else "No"),
        ("Broad-line component", "Yes" if broad_present else "No"),
        ("Outflow component", "Yes" if outflow_present else "No"),
    ]
    for key, label in (
        ("FWHM_ST", "Stellar continuum"),
        ("FWHM_NL", "Narrow line"),
        ("FWHM_OUT", "Outflow"),
        ("FWHM_BL", "Broad line"),
    ):
        value = spectral_values.get(key.lower())
        if value not in (None, "", "\u2014"):
            error = spectral_values.get(("E_" + key).lower())
            shown_value = display_value(key, value)
            if error not in (None, "", "\u2014"):
                try:
                    error = abs(float(error))
                except (TypeError, ValueError):
                    pass
                shown_value += " \u00b1 " + display_value("E_" + key, error)
            spectrum_diagnostics.append((f"{label} FWHM (km/s)", shown_value))

    velocity_offset = next(
        (
            (column, value)
            for column, value in spectral_values.items()
            if any(term in column for term in (
                "voff", "v_offset", "v_off", "velocity_offset", "velocity_out",
            ))
        ),
        None,
    )
    if velocity_offset:
        offset_column, offset_value = velocity_offset
        spectrum_diagnostics.append((
            "Outflow velocity offset",
            display_value(offset_column, offset_value),
        ))
    elif outflow_present:
        spectrum_diagnostics.append((
            "Outflow velocity offset",
            "Not provided in eCSC_spectral_information.fits",
        ))
    else:
        spectrum_diagnostics.append((
            "Outflow velocity offset",
            "Not applicable (no outflow component)",
        ))

    return render_template(
        "source.html",
        name=source_name,
        source_id=source_id,
        ra=ra, dec=dec, ra_hms=ra_hms, dec_dms=dec_dms,
        flags=flags,
        general_info=general_info,
        optical_catalogs=optical_catalogs,
        infrared_catalogs=infrared_catalogs,
        columns=columns,
        spectral_columns=spectral_columns,
        spectrum_diagnostics=spectrum_diagnostics,
        spectrum_file_available=spectrum_file_available,
        spectrum_message=spectrum_message,
    )


@app.route("/source/<path:name>")
def source(name):
    table, index = get_table()
    i = index.get(name.strip().lower())
    if i is None:
        abort(404)
    return render_source_row(table, table[i], i)


@app.route("/source/id/<int:source_id>")
def source_by_id(source_id):
    table, _ = get_table()
    if source_id < 0 or source_id >= len(table):
        abort(404)
    return render_source_row(table, table[source_id], source_id)


@app.route("/source/master/<int:master_id>")
def source_by_master_id(master_id):
    master_sources = get_master_sources()
    if master_id < 0 or master_id >= len(master_sources):
        abort(404)
    _, name, ra, dec = master_sources[master_id]
    table, index = get_table()
    source_id = index.get(name.lower())
    if source_id is not None:
        return render_source_row(table, table[source_id], source_id)
    ra_hms, dec_dms = sexagesimal(ra, dec)
    return render_template(
        "source.html",
        name=name,
        source_id=None,
        ra=ra,
        dec=dec,
        ra_hms=ra_hms,
        dec_dms=dec_dms,
        flags=[
            {"label": label, "color": color, "set": False}
            for label, color in FLAG_INFO.values()
        ],
        columns=[
            ("Master-level catalog source", "Yes"),
            ("RA", f"{ra:.8f}"),
            ("Dec", f"{dec:.8f}"),
            ("Has spectral fit", "No"),
        ],
    )
def _valid_point(lat, lon):
    return (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
            and -90 <= lat <= 90 and -180 <= lon <= 180)


# ---- near the top of app.py, with the other imports ----
# from ecsc.common import DATA as ECSC_DATA_DIR, USERS_DB
# from us_regions import us_region

# ---- with the other helpers (replaces get_user_region_map / get_user_institution_map) ----
INSTITUTION_LOCATIONS_FILE = ECSC_DATA_DIR / "institution_locations.json"


def _valid_point(lat, lon):
    return (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
            and -90 <= lat <= 90 and -180 <= lon <= 180)


def get_user_country_map():
    """Count approved users per country (the US is split into four broad regions).

    Institution names and exact coordinates never leave the server: the result
    holds only a country or US-region label, a fixed point for it, and a count.
    """
    counts = {}
    if USERS_DB.is_file():
        connection = sqlite3.connect(f"{USERS_DB.resolve().as_uri()}?mode=ro", uri=True)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
            if "institution" in columns:
                where = "approved=1 AND " if "approved" in columns else ""
                rows = connection.execute(
                    f"SELECT institution FROM users WHERE {where}"
                    "institution IS NOT NULL AND TRIM(institution) != ''"
                ).fetchall()
                for (institution,) in rows:
                    key = " ".join(institution.split()).casefold()
                    counts[key] = counts.get(key, 0) + 1
        finally:
            connection.close()

    try:
        locations = json.loads(INSTITUTION_LOCATIONS_FILE.read_text())
    except (OSError, ValueError) as error:
        app.logger.warning("Could not read %s: %s", INSTITUTION_LOCATIONS_FILE, error)
        locations = {}

    places_by_bucket, country_groups, unlocated = {}, set(), 0
    for key, count in counts.items():
        loc = locations.get(key) or {}
        lat, lon = loc.get("lat"), loc.get("lon")
        country = (loc.get("country") or "").strip()
        code = (loc.get("country_code") or "").strip().upper()
        group = code or country.casefold()
        if not _valid_point(lat, lon) or not group:
            unlocated += count
            continue
        country_groups.add(group)
        point = (loc.get("country_lat"), loc.get("country_lon"))
        if not _valid_point(*point):
            # Older entry without a country point: use the location rounded to 5 degrees
            # (about 500 km) until `geocode_institutions.py --backfill` is run.
            point = (round(lat / 5) * 5, round(lon / 5) * 5)
        label, bucket = country or code, group
        if code == "US":
            region = us_region(loc.get("state"))   # broad Census region, never the state
            if region:
                label, point, bucket = region[0], region[1:], "US:" + region[0]
        entry = places_by_bucket.setdefault(
            bucket, {"label": label, "lat": point[0], "lon": point[1], "count": 0}
        )
        entry["count"] += count

    places = sorted(places_by_bucket.values(), key=lambda p: (-p["count"], p["label"].casefold()))
    return {
        "places": places,
        "total_users": sum(counts.values()),
        "unlocated_users": unlocated,
        "country_count": len(country_groups),
    }


# ---- replace the existing /about/users route ----
@app.route("/about/users")
def users():
    return render_template(
        "about/our_users.html",
        page_title="Our Users",
        **get_user_country_map(),
    )
@app.route("/api/spectrum/<int:source_id>")
def api_source_spectrum(source_id):
    table, _ = get_table()
    if source_id < 0 or source_id >= len(table):
        abort(404)
    source_name = clean_name(table["name"][source_id])
    spectral_info = get_spectral_information(source_name) or {}
    spectrum_filename = spectral_info.get("NBURSTS_file")
    if not _has_catalog_value(spectrum_filename):
        fit = get_fit_sources().get(source_name)
        spectrum_filename = fit[4] if fit and fit[3] else None
    if not _has_catalog_value(spectrum_filename):
        return jsonify(error="No NBURSTS spectrum is available for this source."), 404
    spectrum_path = _nbursts_spectrum_path(spectrum_filename)
    if spectrum_path is None:
        return jsonify(
            error=(
                f"The NBURSTS spectrum file {spectrum_filename} is not available on "
                "this server. Install it in the configured NBURSTS spectra directory "
                "(ECSC_NBURSTS_SPECTRA_DIR)."
            )
        ), 404
    return jsonify(_load_nbursts_spectrum(
        spectrum_path, source_name, _fit_component_labels(source_name)
    ))


@app.route("/sources")
def source_search():
    table, _ = get_table()
    embedded = request.args.get("embedded") == "1"
    try:
        highlight_id = int(request.args.get("highlight_id", ""))
    except ValueError:
        highlight_id = None
    if highlight_id is not None and not 0 <= highlight_id < len(table):
        highlight_id = None
    query = request.args.get("q", "").strip()
    min_text = request.args.get("lum_min", "").strip()
    max_text = request.args.get("lum_max", "").strip()
    redshift_min_text = request.args.get("redshift_min", "").strip()
    redshift_max_text = request.args.get("redshift_max", "").strip()
    center_ra_text = request.args.get("ra", "").strip()
    center_dec_text = request.args.get("dec", "").strip()
    radius_text = request.args.get("radius_arcsec", "").strip()
    advanced = request.args.get("advanced") == "1"
    columns_were_submitted = "columns_present" in request.args
    requested_columns = request.args.getlist("column")
    category_filter = request.args.getlist("category")
    agn_method_filter = request.args.getlist("agn_method")
    type_filter = request.args.getlist("type1")
    nbursts_filter = request.args.getlist("nbursts")
    has_spectral_fit = request.args.get("has_spectral_fit") == "1"
    has_spectrum = request.args.get("has_spectrum") == "1" or has_spectral_fit
    detected_band = request.args.get("detected_band", "").strip().lower()
    detected_catalog = request.args.get("detected_catalog", "").strip().lower()
    error = None
    bound_texts = {
        "lum_min": min_text, "lum_max": max_text,
        "redshift_min": redshift_min_text, "redshift_max": redshift_max_text,
    }
    bound_values = {}
    for key, text in bound_texts.items():
        try:
            bound_values[key] = float(text) if text else None
        except ValueError:
            bound_values[key] = None
            if not error:
                error = "Enter all search bounds as numbers."
    for lower, upper, label in (
        ("lum_min", "lum_max", "Luminosity"),
        ("redshift_min", "redshift_max", "Redshift"),
    ):
        lower_value, upper_value = bound_values[lower], bound_values[upper]
        if not error and any(
            value is not None and not math.isfinite(value)
            for value in (lower_value, upper_value)
        ):
            error = f"{label} bounds must be finite numbers."
        if not error and lower_value is not None and upper_value is not None and lower_value > upper_value:
            error = f"Minimum {label} must not exceed maximum {label}."
    lum_min, lum_max = bound_values["lum_min"], bound_values["lum_max"]
    redshift_min, redshift_max = bound_values["redshift_min"], bound_values["redshift_max"]

    center_ra = center_dec = radius_arcsec = None
    try:
        center_ra = float(center_ra_text) if center_ra_text else None
        center_dec = float(center_dec_text) if center_dec_text else None
        radius_arcsec = float(radius_text) if radius_text else None
    except ValueError:
        error = error or "Enter the center coordinates and search radius as numbers."
    if not error and ((center_ra is None) != (center_dec is None)):
        error = "Enter both right ascension and declination for a radius search."
    if not error and radius_arcsec is not None and center_ra is None:
        error = "Enter both right ascension and declination to use a search radius."
    if not error and center_ra is not None:
        if not math.isfinite(center_ra) or not 0 <= center_ra < 360:
            error = "Right ascension must be between 0 and 360 degrees."
        elif not math.isfinite(center_dec) or not -90 <= center_dec <= 90:
            error = "Declination must be between -90 and 90 degrees."
    if not error and radius_arcsec is not None and (
        not math.isfinite(radius_arcsec) or radius_arcsec <= 0 or radius_arcsec > 180 * 3600
    ):
        error = "Search radius must be greater than 0 and no more than 648000 arcseconds."
    catalog_options = {
        band: {key for key, _label in catalogs}
        for band, catalogs in DETECTED_CATALOGS.items()
    }
    if detected_band and detected_band not in catalog_options:
        error = error or "Choose a valid wavelength for the detected-in filter."
    elif detected_catalog and (
        not detected_band
        or detected_catalog not in catalog_options.get(detected_band, set())
    ):
        error = error or "Choose a catalog that belongs to the selected wavelength."

    numeric_columns = [
        column for column in _cache["numeric_columns"]
        if column.lower() not in {"ra", "dec"}
    ]
    result_column_order = list(DEFAULT_RESULT_COLUMNS) + [
        column for column in table.colnames if column not in DEFAULT_RESULT_COLUMNS
    ] + [
        "has_NBURSTS_file", "NBURSTS_file", "spectral_fit_source",
    ]
    available_result_columns = set(result_column_order)
    requested_column_set = (
        set(requested_columns) & available_result_columns
        if columns_were_submitted else set(DEFAULT_RESULT_COLUMNS)
    )
    selected_columns = [
        column for column in result_column_order if column in requested_column_set
    ]
    result_column_labels = {
        column: RESULT_COLUMN_LABELS.get(column, column)
        for column in available_result_columns
    }
    result_columns = [
        {"key": column, "label": result_column_labels[column]}
        for column in selected_columns
    ]
    advanced_bounds = []
    for column in numeric_columns:
        lower_key, upper_key = f"min_{column}", f"max_{column}"
        lower_text, upper_text = request.args.get(lower_key, "").strip(), request.args.get(upper_key, "").strip()
        try:
            lower_value = float(lower_text) if lower_text else None
            upper_value = float(upper_text) if upper_text else None
        except ValueError:
            lower_value = upper_value = None
            error = f"Enter numeric bounds for {column}."
        if not error and any(
            value is not None and not math.isfinite(value)
            for value in (lower_value, upper_value)
        ):
            error = f"Bounds for {column} must be finite numbers."
        if not error and lower_value is not None and upper_value is not None and lower_value > upper_value:
            error = f"Minimum for {column} must not exceed maximum."
        advanced_bounds.append({
            "column": column,
            "lower_key": lower_key,
            "upper_key": upper_key,
            "lower": lower_text,
            "upper": upper_text,
            "active": lower_value is not None or upper_value is not None,
            "lower_value": lower_value,
            "upper_value": upper_value,
        })
    if columns_were_submitted and not selected_columns:
        error = error or "Select at least one result column to display."

    bpt_values, nbursts_values, bpt_classes = get_search_fit_data()
    spectral_catalog_available = SPECTRAL_FITS_FILE.is_file()
    if spectral_catalog_available:
        spectral_source_names, fitted_source_names = get_spectral_fit_availability()
    else:
        spectral_source_names, fitted_source_names = frozenset(), frozenset()
    if (has_spectral_fit or has_spectrum) and not spectral_catalog_available:
        error = error or "Spectral availability filters are unavailable because the spectral information catalog is missing."
    spectrum_values = np.fromiter(
        (name.lower() in spectral_source_names for name in _cache["names"]),
        dtype=bool,
        count=len(table),
    )
    spectral_fit_values = np.fromiter(
        (name.lower() in fitted_source_names for name in _cache["names"]),
        dtype=bool,
        count=len(table),
    )
    category_filter = sorted(set(category_filter) & {"agn", "starforming", "composite", "liner"})
    agn_method_filter = sorted(set(agn_method_filter) & {"wedge", "line", "optical", "xray"})
    type_filter = sorted(set(type_filter) & {"1", "2"})
    nbursts_filter = sorted(set(nbursts_filter) & {"0", "1"})

    source_ids = np.arange(len(table))
    luminosities = _cache["luminosities"]
    redshifts = _cache["redshifts"]
    wedge_values = _cache["ir_wedge"]
    line_values = _cache["ir_line"]
    xray_values = _cache["xray_agn"]
    type1_values = _cache["type1_candidates"]
    ra_values = np.asarray(table["ra"], dtype=float)
    dec_values = np.asarray(table["dec"], dtype=float)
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
    if not error and center_ra is not None and center_dec is not None:
        radius_degrees = (radius_arcsec if radius_arcsec is not None else 60) / 3600
        ra_radians = np.deg2rad(ra_values[source_ids])
        dec_radians = np.deg2rad(dec_values[source_ids])
        center_ra_radians = math.radians(center_ra)
        center_dec_radians = math.radians(center_dec)
        cos_separation = (
            np.sin(dec_radians) * math.sin(center_dec_radians)
            + np.cos(dec_radians) * math.cos(center_dec_radians)
            * np.cos(ra_radians - center_ra_radians)
        )
        separation_degrees = np.rad2deg(np.arccos(np.clip(cos_separation, -1, 1)))
        source_ids = source_ids[
            np.isfinite(separation_degrees) & (separation_degrees <= radius_degrees)
        ]
    for bound in advanced_bounds:
        if not error and bound["active"]:
            values = np.ma.asarray(table[bound["column"]], dtype=float).filled(np.nan)
            valid = np.isfinite(values[source_ids])
            if bound["lower_value"] is not None:
                valid &= values[source_ids] >= bound["lower_value"]
            if bound["upper_value"] is not None:
                valid &= values[source_ids] <= bound["upper_value"]
            source_ids = source_ids[valid]
    if category_filter:
        is_agn = wedge_values | line_values | xray_values | (bpt_values == "AGN")
        is_starforming = bpt_values == "STARFORMING"
        is_composite = bpt_values == "COMPOSITE"
        is_liner = bpt_values == "LINER"
        category_matches = np.zeros(len(table), dtype=bool)
        if "agn" in category_filter:
            category_matches |= is_agn
        if "starforming" in category_filter:
            category_matches |= is_starforming
        if "composite" in category_filter:
            category_matches |= is_composite
        if "liner" in category_filter:
            category_matches |= is_liner
        source_ids = source_ids[category_matches[source_ids]]
    if agn_method_filter:
        method_matches = np.zeros(len(table), dtype=bool)
        if "wedge" in agn_method_filter:
            method_matches |= wedge_values
        if "line" in agn_method_filter:
            method_matches |= line_values
        if "optical" in agn_method_filter:
            method_matches |= bpt_values == "AGN"
        if "xray" in agn_method_filter:
            method_matches |= xray_values
        source_ids = source_ids[method_matches[source_ids]]
    if len(type_filter) == 1:
        is_type1 = type1_values[source_ids]
        source_ids = source_ids[is_type1 if type_filter[0] == "1" else ~is_type1]
    if len(nbursts_filter) == 1:
        source_ids = source_ids[nbursts_values[source_ids] == (nbursts_filter[0] == "1")]
    if has_spectral_fit:
        source_ids = source_ids[spectral_fit_values[source_ids]]
    if has_spectrum:
        source_ids = source_ids[spectrum_values[source_ids]]
    if detected_band in catalog_options and (
        not detected_catalog or detected_catalog in catalog_options[detected_band]
    ):
        selected_catalogs = (
            [detected_catalog] if detected_catalog
            else sorted(catalog_options[detected_band])
        )
        detected_matches = np.zeros(len(table), dtype=bool)
        for catalog in selected_catalogs:
            detected_matches |= get_catalog_match_values(table, catalog)
        source_ids = source_ids[detected_matches[source_ids]]

    has_search_criteria = bool(
        query or any(bound_texts.values()) or category_filter or agn_method_filter
        or type_filter or nbursts_filter or has_spectral_fit or has_spectrum
        or detected_band or center_ra is not None
        or any(bound["lower"] or bound["upper"] for bound in advanced_bounds)
    )
    map_result_ids = (
        [int(source_id) for source_id in source_ids]
        if has_search_criteria and not error else []
    )
    if request.args.get("format") == "json":
        return Response(
            json.dumps({"ids": map_result_ids, "total": len(map_result_ids), "error": error}),
            mimetype="application/json",
        )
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
        rows = []
        for source_id in page_ids:
            name = _cache["names"][source_id]
            fit = fits_by_name.get(name, (False, None, None, False, None))
            row = {
                "id": int(source_id),
                "name": name,
                "ra": float(table["ra"][source_id]),
                "dec": float(table["dec"][source_id]),
                "luminosity": float(luminosities[source_id]) if math.isfinite(luminosities[source_id]) else None,
                "redshift": float(redshifts[source_id]) if math.isfinite(redshifts[source_id]) else None,
                "bpt": bpt_values[source_id] or None,
                "wedge": bool(wedge_values[source_id]),
                "line": bool(line_values[source_id]),
                "has_fit": fit[0],
                "has_nbursts": bool(nbursts_values[source_id]),
            }
            display_values = {}
            for column in selected_columns:
                if column == "name":
                    value = name or "—"
                elif column == "CSC_b_lum":
                    value = f"{luminosities[source_id]:.4e}" if math.isfinite(luminosities[source_id]) else "—"
                elif column == "Rec_Z":
                    value = f"{redshifts[source_id]:.5g}" if math.isfinite(redshifts[source_id]) else "—"
                elif column == "BPT_CLASS":
                    value = bpt_values[source_id] or "—"
                elif column == "IR_AGN_wedge":
                    value = "Yes" if wedge_values[source_id] else "No"
                elif column == "IR_AGN_line":
                    value = "Yes" if line_values[source_id] else "No"
                elif column == "has_spectral_fit":
                    value = "Yes" if spectral_fit_values[source_id] else "No"
                elif column == "has_NBURSTS_file":
                    value = "Yes" if nbursts_values[source_id] else "No"
                elif column == "NBURSTS_file":
                    value = fit[4] or "—"
                elif column == "spectral_fit_source":
                    value = fit[1] or "—"
                else:
                    value = display_value(column, table[column][source_id])
                display_values[column] = value
            row["display_values"] = display_values
            rows.append(row)
    else:
        rows = []

    pages = max(1, math.ceil(total / page_size))
    query_args = {
        "q": query, "lum_min": min_text, "lum_max": max_text,
        "redshift_min": redshift_min_text, "redshift_max": redshift_max_text, "sort": sort,
        "advanced": "1" if advanced else "",
        "ra": center_ra_text, "dec": center_dec_text, "radius_arcsec": radius_text,
        "embedded": "1" if embedded else "",
        "highlight_id": highlight_id if highlight_id is not None else "",
        "dir": "desc" if descending else "asc", "category": category_filter,
        "agn_method": agn_method_filter, "type1": type_filter, "nbursts": nbursts_filter,
        "has_spectral_fit": "1" if has_spectral_fit else "",
        "has_spectrum": "1" if has_spectrum else "",
        "detected_band": detected_band, "detected_catalog": detected_catalog,
        "columns_present": "1", "column": selected_columns,
    }
    for bound in advanced_bounds:
        if bound["lower"]:
            query_args[bound["lower_key"]] = bound["lower"]
        if bound["upper"]:
            query_args[bound["upper_key"]] = bound["upper"]
    return render_template(
        "source_search.html", rows=rows, total=total, page=page, pages=pages,
        bpt_classes=bpt_classes, numeric_columns=numeric_columns,
        query=query, lum_min=min_text, lum_max=max_text, redshift_min=redshift_min_text,
        redshift_max=redshift_max_text, sort=sort, error=error,
        query_args=query_args, descending=descending, category_filter=category_filter,
        agn_method_filter=agn_method_filter, type_filter=type_filter,
        nbursts_filter=nbursts_filter,
        center_ra=center_ra_text, center_dec=center_dec_text, radius_arcsec=radius_text,
        has_spectral_fit=has_spectral_fit, has_spectrum=has_spectrum,
        detected_band=detected_band, detected_catalog=detected_catalog,
        detected_catalogs=DETECTED_CATALOGS,
        spectral_catalog_available=spectral_catalog_available,
        advanced=advanced, advanced_bounds=advanced_bounds,
        longform_groups=longform_field_groups(advanced_bounds, table.colnames),
        selected_columns=selected_columns,
        result_columns=result_columns,
        result_column_labels=result_column_labels,
        embedded=embedded, highlight_id=highlight_id,
        map_result_ids=map_result_ids,
        reset_url=url_for("source_search", embedded="1" if embedded else None),
    )


@app.errorhandler(404)
def not_found(_):
    return render_template("notfound.html"), 404


@app.route("/")
def home():
    return render_template("home.html")


@app.route("/about")
def about():
    return render_template(
        "site_page.html",
        page_title="About enhanced CSC",
        intro="Enhanced CSC brings together a public sky view and tools for exploring the Chandra Source Catalog AGN sample.",
        sections=[
            {
                "title": "Explore the catalog",
                "text": "Search the catalog by source properties without signing in. Sign in to view full source details and download data.",
                "href": url_for("source_search"),
                "link_text": "Search sources",
            },
            {
                "title": "Data and methods",
                "text": "The catalog pages describe the available data products and how the source catalog and spectral-fit supplement are organized.",
                "href": url_for("overview"),
                "link_text": "Catalog overview",
            },
        ],
    )
START_SOURCE = os.environ.get("CSC_AGN_START_SOURCE", "").strip()
START_RA = float(os.environ.get("CSC_AGN_START_RA", 40.09991))
START_DEC = float(os.environ.get("CSC_AGN_START_DEC", -8.43352))
START_FOV_DEG = 0.5


def get_initial_target():
    # A named source wins if CSC_AGN_START_SOURCE is set and found
    if START_SOURCE:
        table, index = get_table()
        i = index.get(START_SOURCE.lower())
        if i is not None:
            return {
                "ra": float(table["ra"][i]),
                "dec": float(table["dec"][i]),
                "fov": START_FOV_DEG,
            }
    return {"ra": START_RA, "dec": START_DEC, "fov": START_FOV_DEG}


def get_initial_target():
    table, index = get_table()
    i = index.get(START_SOURCE.lower()) if START_SOURCE else None
    if i is None:
        candidates = np.flatnonzero(
            _cache["xray_agn"] | _cache["ir_wedge"] | _cache["ir_line"]
        )
        i = int(candidates[0]) if candidates.size else 0
    return {
        "ra": float(table["ra"][i]),
        "dec": float(table["dec"][i]),
        "fov": START_FOV_DEG,
    }


@app.route("/skyviewer")
def skyviewer():
    catalog = request.args.get("catalog", "default")
    if catalog not in {"default", "master", "homepage"}:
        abort(400, description="Unknown skyviewer catalog.")
    return render_template(
        "skyviewer.html",
        signed_in="ecsc_uid" in session,
        spectral_fit_catalog_available=SPECTRAL_FITS_FILE.is_file(),
        master_catalog=catalog in {"master", "homepage"},
        homepage_catalog=catalog == "homepage",
        advanced_url=url_for("source_search"),
        initial_target=get_initial_target(),
    )

@app.route("/about/credits")
def credits(): 
    return render_template("site_page.html", page_title="Credits")
@app.route("/about/team")
def team(): 
    return render_template("site_page.html", page_title="Our team")
@app.route("/behind_the_scenes/analysis")
def analysis(): 
    return render_template("/behind_the_scenes/analysis.html", page_title="Analyzing the eCSC")
@app.route("/behind_the_scenes/processing")
def processing(): 
    return render_template("/behind_the_scenes/processing.html", page_title="Building the eCSC")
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
        has_spectral_fits=SPECTRAL_FITS_FILE.is_file(),
        has_nbursts_archive=NBURSTS_ARCHIVE.is_file(),
    )

@app.route("/data_access/download/catalog")
@login_required
def download_catalog():
    return send_file(DATA_FILE, as_attachment=True, download_name="CSC_AGN_prepared.fits")


@app.route("/data_access/download/spectral-information")
@login_required
def download_spectral_information_fits():
    if not SPECTRAL_FITS_FILE.is_file():
        abort(
            503,
            description=(
                "The eCSC spectral-information FITS file is not available on this server. "
                "Place eCSC_spectral_information.fits in the configured data directory."
            ),
        )
    return send_file(
        SPECTRAL_FITS_FILE,
        as_attachment=True,
        download_name="eCSC_spectral_information.fits",
        mimetype="application/fits",
    )


@app.route("/data_access/download/nbursts-spectra")
@login_required
def download_nbursts_spectra():
    if not NBURSTS_ARCHIVE.is_file():
        abort(
            503,
            description=(
                "The NBURSTS bulk archive is not available yet. "
                "Build it with python -m ecsc.build_nbursts_archive."
            ),
        )
    return send_file(
        NBURSTS_ARCHIVE,
        as_attachment=True,
        download_name="eCSC_NBURSTS_spectra.zip",
        mimetype="application/zip",
    )


@app.route("/data_access/download/spectral-fits.csv")
@login_required
def download_spectral_fits_csv():
    if not SPECTRAL_DB.exists():
        abort(503, description="The spectral-fit supplement has not been built on this server.")

    def generate():
        connection = _spectral_connection()
        try:
            keys = dict.fromkeys(("CSC_ID", "fit_source"))
            for (data_json,) in connection.execute(
                "SELECT data_json FROM spectral_fits ORDER BY rowid"
            ):
                for column in json.loads(data_json):
                    keys.setdefault(column, None)

            columns = list(keys)
            buffer = io.StringIO(newline="")
            writer = csv.DictWriter(
                buffer, fieldnames=columns, extrasaction="ignore",
                delimiter=",", quotechar='"', quoting=csv.QUOTE_MINIMAL,
                lineterminator="\n",
            )
            writer.writeheader()
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

            cursor = connection.execute(
                "SELECT source_name, fit_source, data_json "
                "FROM spectral_fits ORDER BY source_name"
            )
            for source_name, fit_source, data_json in cursor:
                row = {
                    "CSC_ID": source_name,
                    "fit_source": fit_source,
                }
                row.update(json.loads(data_json))
                writer.writerow(row)
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
        finally:
            connection.close()

    return Response(
        stream_with_context(generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="CSC_AGN_spectral_fits.csv"'},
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
@app.route("/data_access/overview")
def overview():
    return render_template(
        "data_access/overview.html",
        page_title="A Guide to the eCSC",
        catalog_columns=get_catalog_column_info(),
        spectral_columns = get_spectral_column_info(),
    )
@app.route('/contact')
def contact(): 
    return render_template('contact.html')


def _unit_vectors(records):
    """Unit vectors for each record's RA/DEC, so cone tests are one matrix product."""
    ra = np.radians(np.fromiter((r["RA"] for r in records), float, len(records)))
    dec = np.radians(np.fromiter((r["DEC"] for r in records), float, len(records)))
    return np.column_stack((
        np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec),
    ))


def _in_cone(vectors, ra0, dec0, radius):
    if radius >= 180:
        return np.ones(len(vectors), dtype=bool)
    ra, dec = math.radians(ra0), math.radians(dec0)
    center = np.array([
        math.cos(dec) * math.cos(ra), math.cos(dec) * math.sin(ra), math.sin(dec),
    ])
    return vectors @ center >= math.cos(math.radians(radius))


def _parse_cone():
    """Return (ra, dec, radius) from the query string, or None if no cone was requested."""
    if not any(key in request.args for key in ("ra", "dec", "radius")):
        return None
    ra0 = request.args.get("ra", type=float)
    dec0 = request.args.get("dec", type=float)
    radius = request.args.get("radius", type=float)
    values = (ra0, dec0, radius)
    if (any(v is None or not math.isfinite(v) for v in values)
            or not -90 <= dec0 <= 90 or radius <= 0):
        abort(400, description="ra, dec and radius must all be valid numbers.")
    return ra0 % 360, dec0, min(radius, MAX_CONE_RADIUS_DEG)


def _cone_payload(dataset, cone):
    records, geometry = _api_data_cache["records"], _api_data_cache["geometry"]
    ra0, dec0, radius = cone
    if dataset != "homepage":
        indices = np.flatnonzero(_in_cone(geometry["vectors"], ra0, dec0, radius))
        return [records[i] for i in indices]

    prepared_all, master_all = records["prepared"], records["master"]
    prepared = [
        prepared_all[i]
        for i in np.flatnonzero(_in_cone(geometry["prepared"], ra0, dec0, radius))
    ]
    master = [
        master_all[i]
        for i in np.flatnonzero(_in_cone(geometry["master"], ra0, dec0, radius))
    ]
    # Master rows point at prepared rows through source_id. Include any matched
    # prepared row that falls just outside the cone so the client can link them.
    have = {row["id"] for row in prepared}
    for row in master:
        source_id = row.get("source_id")
        if source_id is not None and source_id not in have:
            position = geometry["prepared_pos"].get(source_id)
            if position is not None:
                prepared.append(prepared_all[position])
                have.add(source_id)
    return {"master": master, "prepared": prepared}


@app.route("/api/data")
def api_data():
    signed_in = "ecsc_uid" in session
    dataset = request.args.get("catalog", "default")
    if dataset not in {"default", "master", "homepage"}:
        abort(400, description="Unknown skyviewer catalog.")
    cone = _parse_cone()
    key = (
        dataset,
        DATA_FILE.stat().st_mtime_ns,
        MASTER_SOURCES_FILE.stat().st_mtime_ns if dataset in {"master", "homepage"} else None,
        SPECTRAL_DB.stat().st_mtime_ns if SPECTRAL_DB.exists() else None,
        SPECTRAL_FITS_FILE.stat().st_mtime_ns if SPECTRAL_FITS_FILE.is_file() else None,
        signed_in,
    )
    if _api_data_cache["key"] != key:
        if dataset == "homepage":
            records = read_homepage_source_data()
            geometry = {
                "master": _unit_vectors(records["master"]),
                "prepared": _unit_vectors(records["prepared"]),
                "prepared_pos": {r["id"]: i for i, r in enumerate(records["prepared"])},
            }
        else:
            records = read_master_source_data() if dataset == "master" else read_data()
            geometry = {"vectors": _unit_vectors(records)}
        _api_data_cache.update(
            key=key, records=records, geometry=geometry, body=None, gzip_body=None,
        )

    if cone is not None:
        body = app.json.dumps(_cone_payload(dataset, cone)).encode("utf-8")
        gzip_body = None
    else:
        # No cone requested: serve the full catalog, as before
        if _api_data_cache["body"] is None:
            body = app.json.dumps(_api_data_cache["records"]).encode("utf-8")
            _api_data_cache.update(
                body=body, gzip_body=gzip.compress(body, compresslevel=6, mtime=0),
            )
        body, gzip_body = _api_data_cache["body"], _api_data_cache["gzip_body"]

    compressed = request.accept_encodings["gzip"] > 0
    headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
    if compressed:
        headers["Content-Encoding"] = "gzip"
        if gzip_body is None:
            gzip_body = gzip.compress(body, compresslevel=3, mtime=0)
    return Response(
        gzip_body if compressed else body,
        mimetype="application/json",
        headers=headers,
    )


if __name__ == "__main__":
    app.run(debug=True, port=5001)