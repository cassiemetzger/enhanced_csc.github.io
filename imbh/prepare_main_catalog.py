#!/usr/bin/env python3
"""Build a spectral-fit supplement keyed to the main CSC FITS catalog.

    python -m imbh.prepare_main_catalog CSC_AGN_prepared.fits \\
        CSC_AGN_nov16_out.txt imbh_nov16_out.txt

The FITS catalog remains the source of truth for sources and catalogue values.
Spectral results are stored separately and merged by CSC_ID; non-empty values
from the IMBH results take precedence over the general CSC fit results.
"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from astropy.io import fits

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "data" / "CSC_AGN_spectral_fits.sqlite"
DUP_FROM_RESULTS = {
    "csc_id", "ra", "dec", "xray_agn", "ir_agn_wedge", "ir_agn_line",
}
JSON_COLS = {
    "MBH_halpha", "E_MBH_halpha", "MBH_hbeta", "E_MBH_hbeta",
    "MBH_MgII", "E_MBH_MgII", "MBH_CIV", "E_MBH_CIV",
}


def read_results(path):
    results = pd.read_csv(path, sep=" ", comment="#", quotechar='"', low_memory=False)
    if "CSC_ID" not in results:
        raise ValueError(f"{path} has no CSC_ID column")
    results["CSC_ID"] = results["CSC_ID"].astype(str).str.strip()
    if results["CSC_ID"].duplicated().any():
        raise ValueError(f"{path} contains duplicate CSC_ID values")
    return results


def first_number(value):
    if pd.isna(value):
        return None
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    if isinstance(decoded, list):
        decoded = decoded[0] if decoded else None
    try:
        number = float(decoded)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def json_value(value):
    if pd.isna(value):
        return None
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and not np.isfinite(value):
            return None
        return value
    return str(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fits", type=Path, help="CSC_AGN_prepared.fits base catalog")
    parser.add_argument("csc_results", type=Path, help="CSC_AGN_nov16_out.txt")
    parser.add_argument("imbh_results", type=Path, help="imbh_nov16_out.txt")
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT,
        help=f"SQLite supplement output (default: {DEFAULT_OUTPUT})",
    )
    args = parser.parse_args()

    print(f"Reading base source IDs from {args.fits} ...")
    with fits.open(args.fits, memmap=True) as hdus:
        if len(hdus) < 2 or hdus[1].data is None or "name" not in hdus[1].columns.names:
            raise ValueError(f"{args.fits} has no source table with a name column in extension 1")
        base_count = len(hdus[1].data)
        base_names = {
            value.decode("utf-8", "replace").strip() if isinstance(value, bytes) else str(value).strip()
            for value in hdus[1].data["name"]
        }
    if len(base_names) != base_count:
        raise ValueError("The base FITS catalog contains duplicate source names")
    print(f"  {len(base_names)} unique sources")

    print(f"Reading {args.csc_results} ...")
    csc = read_results(args.csc_results)
    print(f"  {len(csc)} rows")
    print(f"Reading preferred IMBH fits from {args.imbh_results} ...")
    imbh = read_results(args.imbh_results)
    print(f"  {len(imbh)} rows")

    csc = csc[csc["CSC_ID"].isin(base_names)].set_index("CSC_ID")
    imbh = imbh[imbh["CSC_ID"].isin(base_names)].set_index("CSC_ID")
    merged = imbh.combine_first(csc)
    if merged.index.has_duplicates:
        raise ValueError("Merged spectral results contain duplicate source names")

    common_columns = [column for column in merged.columns if column.lower() in DUP_FROM_RESULTS]
    merged = merged.drop(columns=common_columns)
    if "NBURSTS_file" in merged:
        merged["NBURSTS_file"] = merged["NBURSTS_file"].map(
            lambda value: os.path.basename(value) if isinstance(value, str) else value
        )
    for column in JSON_COLS.intersection(merged.columns):
        merged[column] = merged[column].map(first_number)

    preferred_names = set(imbh.index)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    if temporary.exists():
        temporary.unlink()
    connection = sqlite3.connect(temporary)
    try:
        connection.execute(
            "CREATE TABLE spectral_fits ("
            "source_name TEXT PRIMARY KEY, has_fit INTEGER NOT NULL, "
            "fit_source TEXT NOT NULL, bpt_class TEXT, has_nbursts INTEGER NOT NULL, "
            "nbursts_file TEXT, data_json TEXT NOT NULL)"
        )
        records = []
        for source_name, row in merged.iterrows():
            values = {column: json_value(value) for column, value in row.items()}
            values = {column: value for column, value in values.items() if value is not None}
            fit_source = "IMBH" if source_name in preferred_names else "CSC_AGN_nov16"
            nbursts_file = values.get("NBURSTS_file")
            records.append((
                source_name, 1, fit_source, values.get("BPT_CLASS"),
                int(isinstance(nbursts_file, str) and bool(nbursts_file.strip())),
                nbursts_file,
                json.dumps(values, ensure_ascii=False, separators=(",", ":")),
            ))
        connection.executemany(
            "INSERT INTO spectral_fits VALUES (?,?,?,?,?,?,?)", records
        )
        connection.execute("CREATE INDEX idx_spectral_fits_source ON spectral_fits(source_name)")
        connection.execute("PRAGMA user_version=1")
        connection.commit()
    finally:
        connection.close()

    os.replace(temporary, output)
    print(f"Wrote {output}")
    print(f"  {len(records)} fitted sources")
    print(f"  {len(preferred_names)} use preferred IMBH fit results")
    return 0


if __name__ == "__main__":
    sys.exit(main())
