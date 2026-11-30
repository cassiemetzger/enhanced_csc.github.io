"""Shared helpers: paths, DB access, spectrum files, and zip/CSV export."""
import io
import json
import os
import re
import sqlite3
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent


def setting(name, *legacy_names, default=None):
    for key in (name, *legacy_names):
        value = os.environ.get(key)
        if value:
            return value
    return default


_default_data = BASE.parent / "data" / "ecsc"
_legacy_default_data = BASE.parent / "data" / "imbh"
_configured_data = setting("ECSC_DATA", "IMBH_DATA", "PORTAL_DATA")
DATA = Path(
    _configured_data
    if _configured_data
    else _legacy_default_data if _legacy_default_data.exists() and not _default_data.exists()
    else _default_data
)
CATALOG_DB = DATA / "catalog.db"
USERS_DB = DATA / "users.db"
SPECTRA_DIR = DATA / "spectra"
RELEASE_ZIP = DATA / "release" / "full_release.zip"

# Columns that identify / describe a source in every export
ID_COLS = ["name", "ra", "dec"]


def qcol(name):
    """Quote a column name for SQLite."""
    return '"' + name.replace('"', '""') + '"'


def slug(name):
    return re.sub(r"[^A-Za-z0-9+\-]+", "_", name).strip("_")


def catalog_con():
    con = sqlite3.connect(f"file:{CATALOG_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def column_meta(con):
    """-> {'catalog': [...], 'fit': [...]} column names in table order."""
    rows = con.execute("SELECT name, origin FROM colmeta ORDER BY ord").fetchall()
    out = {"catalog": [], "fit": []}
    for r in rows:
        out[r["origin"]].append(r["name"])
    return out


def spectrum_file(name):
    return SPECTRA_DIR / f"{slug(name)}.json"


def load_spectrum(name):
    p = spectrum_file(name)
    if not p.exists():
        return None
    return json.loads(p.read_text())


def spectrum_to_csv(sp):
    cols = {"wavelength": sp["wave"], "flux": sp["flux"]}
    if sp.get("err"):
        cols["flux_err"] = sp["err"]
    if sp.get("model"):
        cols["model"] = sp["model"]
    for k, v in (sp.get("components") or {}).items():
        cols[k] = v
    header = (f"# {sp.get('name', '')} | {sp.get('survey', '')} | {sp.get('source_file', '')}\n"
              f"# wavelength: {sp.get('wave_unit', '')} ; flux: {sp.get('flux_unit', '')}\n")
    return header + pd.DataFrame(cols).to_csv(index=False)


def _readme(n_sources, n_fits, n_spec, cols):
    return f"""IMBH candidate sample -- data release ({date.today().isoformat()})

sources_catalog.csv   {n_sources} sources: Chandra Source Catalog / WISE / SDSS / DESI properties
                      plus has_fit / has_spectrum flags.
spectral_fits.csv     {n_fits} sources with emission-line spectral fits (one row per source,
                      keyed by `name`). Line columns are <line>_<component> with
                      components NL (narrow), OUT (outflow), BL (broad); E_<...> are errors.
spectra/              {n_spec} per-source spectra (CSV): wavelength, flux, flux_err, model.
                      Wavelengths are observed-frame unless the header says otherwise.

Column groups
  catalog columns : {len(cols['catalog'])}
  fit columns     : {len(cols['fit'])}

Missing values are empty cells. Sentinel IDs (9999 / -999) in the SDSS/DESI
identifier columns have been converted to empty.
"""


def build_zip(dest, ids=None):
    """Write a release zip to `dest` (path or file object). ids=None -> everything."""
    con = catalog_con()
    cols = column_meta(con)
    where, params = "", []
    if ids is not None:
        where = "WHERE id IN (SELECT value FROM json_each(?))"
        params = [json.dumps([int(i) for i in ids])]
    cat_cols = [c for c in cols["catalog"]] + ["has_fit", "has_spectrum"]
    cat = pd.read_sql_query(f"SELECT {', '.join(qcol(c) for c in cat_cols)} FROM sources {where} ORDER BY id",
                            con, params=params)
    fit_cols = ["name"] + cols["fit"]
    fit = pd.read_sql_query(
        f"SELECT {', '.join(qcol(c) for c in fit_cols)} FROM sources "
        f"{'WHERE has_fit=1 AND id IN (SELECT value FROM json_each(?))' if ids is not None else 'WHERE has_fit=1'} ORDER BY id",
        con, params=params)
    con.close()

    n_spec = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("sources_catalog.csv", cat.to_csv(index=False))
        z.writestr("spectral_fits.csv", fit.to_csv(index=False))
        for nm in cat.loc[cat["has_spectrum"] == 1, "name"]:
            sp = load_spectrum(nm)
            if sp:
                z.writestr(f"spectra/{slug(nm)}.csv", spectrum_to_csv(sp))
                n_spec += 1
        z.writestr("README.txt", _readme(len(cat), len(fit), n_spec, cols))
    return n_spec


def build_release():
    RELEASE_ZIP.parent.mkdir(parents=True, exist_ok=True)
    tmp = RELEASE_ZIP.with_suffix(".tmp")
    n = build_zip(tmp)
    os.replace(tmp, RELEASE_ZIP)
    return n
