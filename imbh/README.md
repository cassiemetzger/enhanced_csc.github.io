# Source search and account portal

The main site searches the complete `CSC_AGN_prepared.fits` catalog by source name and optional
X-ray luminosity range. Luminosity is a filter, not a separate source group. Download the full
catalog and its spectral-fit supplement from the site's **Main Catalog Downloads** page.

## Run it

```bash
pip install -r requirements.txt

# 1. build the database from your two files (already done once; data/catalog.db is included)
python prepare_data.py imbh_sample_102026_prepared.fits CSC_AGN_nov16_out.txt

# 2. create the first user
export PORTAL_SECRET_KEY=$(python -c "import secrets;print(secrets.token_hex(32))")   # keep this stable
flask --app app add-user you@institution.edu

# 3. run
python app.py                                   # dev:  http://localhost:8000
gunicorn -w 3 -b 127.0.0.1:8000 app:app         # production, behind nginx/Caddy with HTTPS
```

Docker: `docker build -t imbh . && docker run -p 8000:8000 -v $PWD/data:/data -e PORTAL_SECRET_KEY=... imbh`

### Settings (environment variables)
| Variable | Meaning |
|---|---|
| `PORTAL_SECRET_KEY` | session-signing key (otherwise generated once into `data/secret_key`) |
| `PORTAL_REGISTRATION` | `closed` (default; add users with `flask add-user`), `code` (self-register with `PORTAL_INVITE_CODE`), or `open` |
| `PORTAL_INVITE_CODE` | code required when registration is `code` |
| `PORTAL_HTTPS=1` | marks the session cookie Secure — set this once you serve over HTTPS (required in production) |
| `PORTAL_DATA` | where `catalog.db`, `users.db`, `spectra/`, `release/` live (default `./data`) |
| `PORTAL_TITLE` | site title |

## Hosting
Sign-in needs a server process, so static hosts (GitHub Pages, Netlify static, S3-only) will **not** work.
Anything that runs Python does: a VM/your institute's server (gunicorn + nginx/Caddy), Docker hosts
(Fly.io, Render, Railway, Cloud Run — mount a persistent volume at `PORTAL_DATA`), or PythonAnywhere.
Always serve over HTTPS. If your institution requires SSO (Shibboleth/ORCID/Google), the `login_required`
decorator in `app.py` is the single place to swap.

## Adding spectra
The FITS/ECSV files contain only *pointers* to spectra, not the spectra themselves. Put the files in a folder and run:

```bash
python ingest_spectra.py /path/to/spectra
```

Files are matched by name to the `source_file` column (e.g. `spec-7144-56564-0188.fits`,
`desiSp1d_40064-thru20220101-2712.fits`) or to the basename of `NBURSTS_file`
(e.g. `nbursts_sdss_07144_56564_00188.fits`). If both exist for a source the NBURSTS output wins.
The script writes `data/spectra/<source>.json`, updates the `has_spectrum` flags and rebuilds the full-download zip.
Readers exist for SDSS-style tables (`loglam`/`flux`/`ivar`/`model`), DESI per-arm (`B/R/Z_FLUX`…) files,
any FITS table with recognisable wave/flux columns, and plain `wave flux [err model]` text/CSV.
Anything it cannot read is listed — the readers are short (`READERS` in `ingest_spectra.py`).

Per-source JSON schema (you can also generate these yourself):
`{"name","survey","z","source_file","wave_unit","flux_unit","wave":[…],"flux":[…],"err":[…]|null,"model":[…]|null,"components":{"label":[…]}|null}`

## Data notes
* Only sources in the FITS file are included; the other ~33k rows of the ECSV are dropped.
* `RA`, `DEC`, `XRAY_AGN`, `IR_AGN_wedge`, `IR_AGN_line` appear in both files (verified identical); the FITS copy is kept.
* `MBH_*` columns (JSON lists in the ECSV) are stored as plain numbers.
* `NBURSTS_file` is stored as a bare file name — your cluster path (`/pool/fleming1/...`) is not published.
* SDSS/DESI ID columns using `9999` / `-999` as "none" are stored as empty. Spaced columns (`sdss plate`) became `spec_sdss_plate`
  because SQLite column names are case-insensitive and the FITS already has `SDSS_PLATE`.
* No units are attached to the line-flux columns because none are given in the ECSV header — add them to the README/site once confirmed.

## Files
`app.py` web app · `common.py` DB/zip helpers · `prepare_data.py` build DB · `ingest_spectra.py` load spectra ·
`minimal_fits.py` fallback FITS reader (used only if astropy is absent) · `templates/`, `static/` UI.
