#!/usr/bin/env python3
"""Merge the sample FITS table with the spectral-fit ECSV into data/catalog.db.

    python -m imbh.prepare_data imbh_sample_102026_prepared.fits CSC_AGN_nov16_out.txt

Only sources present in the FITS file are kept (the ECSV covers ~35k CSC AGN).
"""
import argparse
import json
import os
import sqlite3
import sys

import numpy as np
import pandas as pd

from . import common

# Columns that exist in both files; the FITS version is kept.
DUP_FROM_ECSV = ["CSC_ID", "RA", "DEC", "XRAY_AGN", "IR_AGN_wedge", "IR_AGN_line"]
# SDSS/DESI identifier columns that use 9999 / -999 as "no value"
SENTINEL_COLS = ["spec_sdss_plate", "spec_sdss_mjd", "spec_sdss_fiberid", "spec_sdss_field",
                 "spec_desi_tile", "spec_desi_lastnight", "spec_desi_fiberid"]
JSON_COLS = ["MBH_halpha", "E_MBH_halpha", "MBH_hbeta", "E_MBH_hbeta",
             "MBH_MgII", "E_MBH_MgII", "MBH_CIV", "E_MBH_CIV"]


def load_fits_table(path):
    try:
        from astropy.table import Table
        t = Table.read(path, hdu=1)
        df = pd.DataFrame({c: np.asarray(t[c].filled(np.nan) if hasattr(t[c], "filled") and t[c].dtype.kind == "f"
                                         else t[c]) for c in t.colnames if len(t[c].shape) == 1})
        skipped = [c for c in t.colnames if len(t[c].shape) != 1]
        if skipped:
            print("  skipped array columns:", skipped)
    except ImportError:
        print("  astropy not installed -> using bundled minimal FITS reader")
        from .minimal_fits import read_first_table
        df = pd.DataFrame(read_first_table(path))
    for c in df.columns:
        s = df[c]
        if s.dtype.kind in "SO":
            df[c] = s.map(lambda v: v.decode("ascii", "replace") if isinstance(v, bytes) else v)
        if df[c].dtype.kind == "O" or str(df[c].dtype) in ("str", "string"):
            df[c] = df[c].astype("string").str.strip().replace("", pd.NA).astype(object)
        elif df[c].dtype.byteorder not in ("=", "|"):
            df[c] = df[c].astype(df[c].dtype.newbyteorder("="))
    return df


def first_number(v):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return np.nan
    try:
        x = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return np.nan
    if isinstance(x, list):
        x = x[0] if x else np.nan
    try:
        return float(x)
    except (TypeError, ValueError):
        return np.nan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fits")
    ap.add_argument("ecsv")
    a = ap.parse_args()

    print("Reading FITS ...")
    cat = load_fits_table(a.fits)
    # e.g. 'sdss plate' -> 'spec_sdss_plate' (avoids clashing with SDSS_PLATE, SQLite is case-insensitive)
    cat.columns = [("source_file" if c == "source file" else "spec_" + c.replace(" ", "_")) if " " in c else c
                   for c in cat.columns]
    for c in SENTINEL_COLS:
        if c in cat:
            cat[c] = cat[c].where(~cat[c].isin([9999, -999]))
    for c in ("spec_sdss_run",):
        if c in cat:
            cat[c] = cat[c].where(cat[c] != "none")
    assert cat["name"].is_unique, "duplicate source names in FITS"
    print(f"  {len(cat)} sources, {cat.shape[1]} columns")

    print("Reading ECSV (this takes a few seconds) ...")
    fit = pd.read_csv(a.ecsv, sep=" ", comment="#", quotechar='"', low_memory=False)
    print(f"  {len(fit)} rows, {fit.shape[1]} columns")
    fit["CSC_ID"] = fit["CSC_ID"].astype(str).str.strip()
    fit = fit[fit["CSC_ID"].isin(set(cat["name"]))].copy()
    print(f"  {len(fit)} rows match sources in the FITS file")

    # consistency check on duplicated columns
    m = cat.merge(fit, left_on="name", right_on="CSC_ID", how="inner")
    for fc, ec in [("ra", "RA"), ("dec", "DEC")]:
        print(f"  max |{fc} - {ec}| = {np.nanmax(np.abs(m[fc] - m[ec])):.2e} deg")
    for fc, ec in [("xray_agn", "XRAY_AGN"), ("IR_AGN_wedge", "IR_AGN_wedge_y"), ("IR_AGN_line", "IR_AGN_line_y")]:
        fc = fc + "_x" if fc + "_x" in m else fc
        if fc in m and ec in m:
            print(f"  {fc.replace('_x', '')}: {int((m[fc].astype(bool) != m[ec].astype(bool)).sum())} disagreements")

    for c in JSON_COLS:
        if c in fit:
            fit[c] = fit[c].map(first_number)
    if "NBURSTS_file" in fit:   # publish only the file name, not the cluster path
        fit["NBURSTS_file"] = fit["NBURSTS_file"].map(
            lambda p: os.path.basename(p) if isinstance(p, str) else None)
    fit = fit.drop(columns=[c for c in DUP_FROM_ECSV if c in fit and c != "CSC_ID"])
    fit = fit.rename(columns={"CSC_ID": "_fit_key"})

    # avoid case-insensitive collisions (SQLite is case-insensitive)
    taken = {c.lower() for c in cat.columns}
    ren = {}
    for c in fit.columns:
        if c != "_fit_key" and c.lower() in taken:
            ren[c] = c + "_fit"
            print(f"  renamed fit column {c} -> {c}_fit")
        taken.add(ren.get(c, c).lower())
    fit = fit.rename(columns=ren)

    df = cat.merge(fit, left_on="name", right_on="_fit_key", how="left")
    df["has_fit"] = df["_fit_key"].notna().astype(int)
    df = df.drop(columns="_fit_key")
    df.insert(0, "id", np.arange(1, len(df) + 1))
    if common.SPECTRA_DIR.exists():
        df["has_spectrum"] = [int(common.spectrum_file(n).exists()) for n in df["name"]]
    else:
        df["has_spectrum"] = 0

    fit_cols = [c for c in fit.columns if c != "_fit_key"]
    cat_cols = list(cat.columns)

    common.DATA.mkdir(parents=True, exist_ok=True)
    common.SPECTRA_DIR.mkdir(parents=True, exist_ok=True)
    if common.CATALOG_DB.exists():
        common.CATALOG_DB.unlink()
    con = sqlite3.connect(common.CATALOG_DB)
    df.to_sql("sources", con, index=False)
    meta = [(c, "catalog", i) for i, c in enumerate(cat_cols)] + \
           [(c, "fit", len(cat_cols) + i) for i, c in enumerate(fit_cols)]
    con.execute("CREATE TABLE colmeta (name TEXT, origin TEXT, ord INTEGER)")
    con.executemany("INSERT INTO colmeta VALUES (?,?,?)", meta)
    for c in ("name", "Rec_Z", "survey", "BPT_CLASS", "has_fit", "has_spectrum"):
        if c in df:
            con.execute(f'CREATE INDEX idx_{c} ON sources("{c}")')
    con.commit()
    con.close()

    print(f"\nWrote {common.CATALOG_DB}")
    print(f"  sources: {len(df)} | with spectral fit: {int(df.has_fit.sum())} | "
          f"with spectrum file: {int(df.has_spectrum.sum())}")
    print(f"  columns: {len(cat_cols)} catalog + {len(fit_cols)} fit")
    n = common.build_release()
    print(f"Built {common.RELEASE_ZIP} ({n} spectra)")


if __name__ == "__main__":
    sys.exit(main())
