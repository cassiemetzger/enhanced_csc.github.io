#!/usr/bin/env python3
"""Convert uploaded spectrum files into the per-source JSON the website plots.

    python -m ecsc.ingest_spectra /path/to/spectra_dir [--no-release]

Files are matched to sources by file name against:
  * the FITS column `source_file`   (e.g. spec-7144-56564-0188.fits, desiSp1d_...fits)
  * the ECSV `NBURSTS_file` basename (e.g. nbursts_sdss_07144_56564_00188.fits)
If a source has both, the NBURSTS output (which can carry the model fit) takes priority.
Also accepted: plain .csv/.txt/.dat with columns wave, flux [, err, model].

Reading FITS needs astropy.  Unrecognised layouts are listed at the end -- send me an
example and the reader is a few lines to add (see READERS below).
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np

from . import common

WAVE = ("wave", "wavelength", "lam", "lambda", "loglam", "wave_obs")
FLUX = ("flux", "spec", "flux_obs", "observed")
ERR = ("err", "error", "flux_err", "sigma", "noise")
IVAR = ("ivar", "flux_ivar")
MODEL = ("model", "bestfit", "best_fit", "fit", "synth", "total_model")


def _pick(names, options):
    low = {n.lower(): n for n in names}
    for o in options:
        if o in low:
            return low[o]
    return None


def _finish(wave, flux, err=None, model=None, comps=None, **meta):
    wave, flux = np.asarray(wave, float), np.asarray(flux, float)
    ok = np.isfinite(wave) & np.isfinite(flux)
    order = np.argsort(wave[ok])

    def clean(a, nd=6):
        if a is None:
            return None
        a = np.asarray(a, float)[ok][order]
        return [None if not np.isfinite(v) else float(f"{v:.{nd}g}") for v in a]
    out = dict(meta)
    out.update(wave=[round(float(v), 3) for v in wave[ok][order]], flux=clean(flux),
               err=clean(err), model=clean(model),
               components={k: clean(v) for k, v in (comps or {}).items()} or None)
    return out


def read_text(p):
    arr = np.genfromtxt(p, names=True, comments="#", dtype=float, invalid_raise=False)
    names = arr.dtype.names
    w, f = _pick(names, WAVE), _pick(names, FLUX)
    if not (w and f):
        raise ValueError(f"need wave/flux columns, found {names}")
    e, m = _pick(names, ERR), _pick(names, MODEL)
    return _finish(arr[w], arr[f], arr[e] if e else None, arr[m] if m else None)


def _table_to_spec(tab):
    names = tab.colnames
    w, f = _pick(names, WAVE), _pick(names, FLUX)
    if not (w and f):
        return None
    wave = np.asarray(tab[w], float).ravel()
    if w.lower() == "loglam":
        wave = 10 ** wave
    flux = np.asarray(tab[f], float).ravel()
    e, iv, m = _pick(names, ERR), _pick(names, IVAR), _pick(names, MODEL)
    err = np.asarray(tab[e], float).ravel() if e else None
    if err is None and iv:
        with np.errstate(divide="ignore", invalid="ignore"):
            err = 1 / np.sqrt(np.asarray(tab[iv], float).ravel())
    model = np.asarray(tab[m], float).ravel() if m else None
    return _finish(wave, flux, err, model)


def read_fits(p):
    from astropy.io import fits
    from astropy.table import Table
    with fits.open(p) as hdul:
        # DESI coadd-style: B/R/Z arms in separate HDUs
        arms = [a for a in "BRZ" if f"{a}_FLUX" in hdul and f"{a}_WAVELENGTH" in hdul]
        if arms:
            W = np.concatenate([hdul[f"{a}_WAVELENGTH"].data for a in arms])
            F = np.concatenate([np.atleast_2d(hdul[f"{a}_FLUX"].data)[0] for a in arms])
            I = np.concatenate([np.atleast_2d(hdul[f"{a}_IVAR"].data)[0] for a in arms]) \
                if all(f"{a}_IVAR" in hdul for a in arms) else None
            with np.errstate(divide="ignore", invalid="ignore"):
                E = 1 / np.sqrt(I) if I is not None else None
            return _finish(W, F, E)
        for h in hdul:
            if isinstance(h, (fits.BinTableHDU, fits.TableHDU)):
                s = _table_to_spec(Table(h.data))
                if s:
                    return s
    raise ValueError("no wavelength/flux table found")


READERS = {".fits": read_fits, ".fit": read_fits, ".csv": read_text, ".txt": read_text, ".dat": read_text}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("directory")
    ap.add_argument("--no-release", action="store_true", help="skip rebuilding the full-download zip")
    a = ap.parse_args()

    con = sqlite3.connect(common.CATALOG_DB)
    rows = con.execute("SELECT id, name, survey, source_file, NBURSTS_file, Rec_Z FROM sources").fetchall()
    by_raw = {r[3]: r for r in rows if r[3]}
    by_nb = {r[4]: r for r in rows if r[4]}

    files = [p for p in Path(a.directory).rglob("*") if p.is_file()]
    chosen = {}   # name -> (priority, path, row)
    unmatched = []
    for p in files:
        key = p.name
        stem_variants = {key} | {p.stem + e for e in (".fits", ".fit")}
        hit = None
        for k in stem_variants:
            if k in by_nb:
                hit = (2, by_nb[k])
            elif k in by_raw:
                hit = (1, by_raw[k])
            if hit:
                break
        if not hit:
            unmatched.append(p)
            continue
        pr, row = hit
        if row[1] not in chosen or pr > chosen[row[1]][0]:
            chosen[row[1]] = (pr, p, row)

    common.SPECTRA_DIR.mkdir(parents=True, exist_ok=True)
    ok, failed = 0, []
    for name, (_, p, row) in chosen.items():
        rd = READERS.get(p.suffix.lower())
        try:
            if rd is None:
                raise ValueError(f"unsupported extension {p.suffix}")
            sp = rd(p)
            sp.update(name=name, survey=row[2], source_file=p.name, z=row[5],
                      wave_unit="Angstrom (observed frame)", flux_unit=sp.get("flux_unit", "as in source file"))
            common.spectrum_file(name).write_text(json.dumps(sp, separators=(",", ":")))
            ok += 1
        except Exception as e:                      # noqa: BLE001
            failed.append((p.name, str(e)))

    con.execute("UPDATE sources SET has_spectrum=0")
    have = {common.slug(r[1]): r[0] for r in rows}
    ids = [have[f.stem] for f in common.SPECTRA_DIR.glob("*.json") if f.stem in have]
    con.executemany("UPDATE sources SET has_spectrum=1 WHERE id=?", [(i,) for i in ids])
    con.commit()
    con.close()

    print(f"scanned {len(files)} files: {ok} spectra written, {len(failed)} failed, {len(unmatched)} not matched to a source")
    print(f"sources with a spectrum on the site: {len(ids)}")
    for n, e in failed[:20]:
        print("  FAILED", n, "-", e)
    for p in unmatched[:10]:
        print("  unmatched:", p.name)
    if not a.no_release:
        common.build_release()
        print("rebuilt", common.RELEASE_ZIP)
    return 0


if __name__ == "__main__":
    sys.exit(main())
