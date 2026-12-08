#!/usr/bin/env python3
"""Repair bad NBURSTS_file values in eCSC_spectral_information.fits.

Some rows hold fragments such as 'nl', 'bl' or 'nbur' instead of a file name.
The results text files still have the right names, so this copies them back.

    python repair_nbursts_column.py \\
        data/eCSC_spectral_information.fits \\
        CSC_AGN_nov16_out.txt imbh_nov16_out.txt \\
        --output data/eCSC_spectral_information_fixed.fits

It never changes the input file. The IMBH results take precedence over the general
CSC results, the same rule prepare_main_catalog.py uses. Only rows whose current
value is not a '.fits' name are touched; 'None' (no spectrum) stays as it is.
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd
from astropy.table import Table


def results_files(path):
    df = pd.read_csv(path, sep=" ", comment="#", quotechar='"', low_memory=False,
                     usecols=["CSC_ID", "NBURSTS_file"])
    df["CSC_ID"] = df["CSC_ID"].astype(str).str.strip()
    return {
        row.CSC_ID: os.path.basename(row.NBURSTS_file)
        for row in df.itertuples()
        if isinstance(row.NBURSTS_file, str) and row.NBURSTS_file.lower().endswith(".fits")
    }


def text(value):
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    return "" if value is np.ma.masked or value is None else str(value).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("fits")
    parser.add_argument("csc_results")
    parser.add_argument("imbh_results")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    if os.path.abspath(args.output) == os.path.abspath(args.fits):
        sys.exit("Choose a different --output file; the input is never overwritten.")

    table = Table.read(args.fits)
    names = {c.lower(): c for c in table.colnames}
    id_col, file_col = names["csc_id"], names["nbursts_file"]

    good = results_files(args.csc_results)
    good.update(results_files(args.imbh_results))      # IMBH wins

    old = [text(v) for v in table[file_col]]
    new, fixed, unfixable = [], 0, []
    for source, value in zip((text(v) for v in table[id_col]), old):
        if value.lower().endswith(".fits") or value == "":
            new.append(value)
        elif source in good:
            new.append(good[source])
            fixed += 1
        else:
            new.append(value)
            if value.lower() != "none":
                unfixable.append((source, value))

    width = max(len(v) for v in new)
    table.replace_column(file_col, np.array(new, dtype=f"U{width}"))
    table.write(args.output, overwrite=True)

    check = Table.read(args.output)
    assert check.colnames == table.colnames and len(check) == len(table), "output differs in shape"
    still_bad = sum(1 for v in check[file_col] if text(v) and not text(v).lower().endswith(".fits")
                    and text(v).lower() != "none")
    print(f"{len(table)} rows; fixed {fixed}; still not a .fits name (excluding 'None'): {still_bad}")
    for source, value in unfixable[:10]:
        print(f"  no replacement found: {source} -> {value!r}")
    print("Wrote", args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())