# Adding sign-in and source search to the enhanced-CSC site

The authentication and account-approval routes are a Flask **blueprint** mounted at `/ecsc`.
The main application provides compact, sign-in-protected search controls in the sky viewer where the previous overplot controls appeared. They filter by source name, RA/Dec and radius, catalog classifications, AGN method, Type 1/2 candidate flag, and NBURSTS-file availability; matches are highlighted on the sky viewer. The **Long form search** link opens the full-catalog search at `/sources`, with numeric fields grouped by Chandra, WISE, AGNDB, SDSS (including LEGACY), DESI, and PanSTARRS. Long-form result columns are selectable; defaults are source name, Chandra coordinates, luminosity, redshift, BPT class, IR AGN flags, and spectral-fit availability.

## What changes in your project

```
your_project/
├── app.py                      ← main catalog, source search and authentication setup
├── templates/
│   ├── index.html              ← source search and downloads menu entries
│   └── source_search.html      ← full-catalog filters, grouped bounds, and selectable result columns
├── ecsc/                       ← authentication and account approval
└── data/                              ← local catalog cache (or use Cloudflare R2)
```

## First run
```bash
pip install -r ecsc/requirements.txt

# create the first administrator
flask --app app ecsc add-user you@institution.edu
flask --app app ecsc grant-admin you@institution.edu

python app.py                   # → http://localhost:5002/sources
```
Users can create accounts from the sign-in page. New accounts remain pending until an administrator approves them; pending users cannot sign in or access protected data. After signing in, administrators see an **Account requests** link and a count of pending requests. Approving grants access; rejecting deletes the pending account. The sky viewer and informational pages stay public; source details and data downloads require sign-in.

Existing deployments can keep using `IMBH_*` or `PORTAL_*` environment variables, the `imbh` Flask CLI group, old `/imbh/...` links, and their existing `data/imbh/` directory. New ECSC settings and paths take precedence when configured; existing login sessions are migrated automatically.

## Settings (environment variables)
| Variable | Meaning |
|---|---|
| `ECSC_DATA` | folder for `catalog.db`, `users.db`, `spectra/`, `release/` (default `data/ecsc/`); mount persistent storage here on the Flask host |
| `ECSC_REGISTRATION` | `open` (default), `code` (self-register with `ECSC_INVITE_CODE`), or `closed`; every self-registered account still requires admin approval |
| `ECSC_INVITE_CODE` | the invite code when registration is `code` |
| `ECSC_HTTPS=1` | marks the session cookie Secure — turn on once the site is served over HTTPS |
| `ECSC_SECRET_KEY` | session-signing key; one is generated once into `data/ecsc/secret_key` if unset |
| `CSC_AGN_STORAGE_BACKEND` | set to `r2` to load catalog files from private Cloudflare R2; default is `local` |
| `R2_ACCOUNT_ID` | Cloudflare account ID used to form the default R2 endpoint |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | S3-compatible credentials for a private R2 token; keep these in host secrets, never in git |
| `R2_BUCKET` | private bucket containing both catalog files |
| `R2_CATALOG_KEY` | object key for the FITS catalog (default `CSC_AGN_prepared.fits`) |
| `R2_SPECTRAL_DB_KEY` | object key for the spectral supplement (default `CSC_AGN_spectral_fits.sqlite`) |
| `R2_ENDPOINT_URL` | optional endpoint override; defaults to `https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `CSC_AGN_DATA_CACHE` | optional local cache directory; R2 mode defaults to `/tmp/csc_agn_data` |

## Things to do before going live
1. **Don't run `app.run(debug=True)` in production.** Debug mode exposes an interactive Python console to anyone who can
   trigger an error; with logins on the site that matters. Serve with gunicorn (`gunicorn -w 3 app:app`) behind nginx/Caddy.
2. **Serve over HTTPS** and set `ECSC_HTTPS=1`.
3. **Keep `data/ecsc/` (or the configured `ECSC_DATA` path) on persistent storage** (it holds `users.db` and may hold the session-signing key). R2 is only for the main catalog files; it does not persist accounts.
4. Back up `data/ecsc/users.db`.

## Using a private Cloudflare R2 bucket for catalog files

The Flask app still runs on a Python-capable host; R2 is only the private object store. Create a private R2 bucket and upload these two objects:

- `CSC_AGN_prepared.fits`
- `CSC_AGN_spectral_fits.sqlite`

You can use different object names by setting `R2_CATALOG_KEY` and `R2_SPECTRAL_DB_KEY`. Create an R2 API token with **Object Read** permission limited to this bucket. Configure `CSC_AGN_STORAGE_BACKEND=r2`, the bucket name, account ID, and access/secret keys as host environment secrets. The app downloads each object into the local cache when it is missing; clear that cache when you replace the objects in R2. No bucket URL is made public.

The sign-in protected downloads include the main FITS catalog, the `eCSC_spectral_information.fits` spectral-fit catalog, the SQLite supplement, CSV downloads, and a ZIP containing the original NBURSTS FITS files. Build that bulk archive on the server with `python -m ecsc.build_nbursts_archive`; it writes `nbursts_spectra.zip` under the ECSC data directory's `release/` folder. The source files occupy about 2.3 GB on disk but have about 11.3 GB of logical FITS data; a sample ZIP compressed to about 46% of its logical size, so allow at least 6 GB of free space for the archive. Actual size can vary. The download link appears after the archive has been built. Place `eCSC_spectral_information.fits` in the configured catalog data directory (`CSC_AGN_DATA_CACHE`, or `data/` in local mode); optionally set `CSC_AGN_SPECTRAL_FITS` to a different path. The spectral-fit CSV includes the data fields expanded into columns and source IDs labeled `CSC_ID`; it omits the portal-only `has_fit` and `has_nbursts` fields. Do not enable public bucket access or publish direct R2 URLs. If a configured R2 object is missing or credentials are incorrect, startup fails with the storage error instead of silently serving incomplete catalog data.

For local development, leave `CSC_AGN_STORAGE_BACKEND` unset (or set it to `local`) and keep the catalog files in `data/`; the existing Google Drive first-run fallback for the FITS file remains available.

## Loading spectra later
```bash
python -m ecsc.ingest_spectra /path/to/spectrum_files
```
Files are matched by name to the `source_file` column (SDSS `spec-…fits`, DESI `desiSp1d_…fits`) or the NBURSTS file name.
Until a source has a spectrum its page says so. Send me one SDSS, one DESI and one NBURSTS file if any fail to read.

On the signed-in source details page (opened with **Full details** in the sky viewer), a source with an NBURSTS FITS file displays its observed spectrum, total fit, additive continuum, and available fit-component arrays. The plot supports panning, zooming, and observed/rest-frame switching when the file contains a valid redshift. It reads files from `ECSC_NBURSTS_SPECTRA_DIR` when configured; otherwise it checks the ECSC spectra directory, `ecsc/data/spectra`, and the usual release spectra locations. Component labels follow the per-source `OUTFLOW`/`BROAD` flags, line measurements, and fit widths: ID 0 is stellar continuum, ID 1 is NL, ID 2 is Outflow when present or Broad otherwise, and ID 3 is Broad when both Outflow and Broad are present.

The homepage sky map overlays three source sets: master-level positions from `data/master_level_sources.tsv` in deep purple, all sources in `CSC_AGN_prepared.fits` in purple, and sources whose fit supplement is `CSC_AGN_nov16` in lavender. The fit overlay is built from the `CSC_AGN_spectral_fits.sqlite` supplement. Both the homepage map and full skyviewer render source positions on an interactive Mollweide projection; drag to pan, scroll or use the zoom buttons to zoom, and use Whole sky to reset. Catalog layers can be toggled independently, and signed-in users can filter the map by AGN or BPT source category. Marker clicks require sign-in; matched sources open their catalog details, while unmatched master-level sources show their name and position.

## Rebuilding the database from new FITS/ECSV files
```bash
python -m ecsc.prepare_data imbh_sample.fits CSC_AGN_out.txt
```

## Updating the main catalog's spectral-fit information
The public site's main source list and base properties come from `CSC_AGN_prepared.fits`.
Build its spectral-fit supplement from that FITS and the two results files:
```bash
python -m ecsc.prepare_main_catalog \
  /path/to/CSC_AGN_prepared.fits \
  /path/to/CSC_AGN_nov16_out.txt \
  /path/to/imbh_nov16_out.txt
```
This writes `data/CSC_AGN_spectral_fits.sqlite`. The FITS remains the base catalog; matched sources
from `CSC_AGN_nov16_out.txt` are marked as having a spectral fit. For matching sources in
`imbh_nov16_out.txt`, non-empty IMBH values take precedence over the general CSC results. The app
reloads the supplement when it changes. Signed-in source pages show the fit measurements and
source provenance, and the sky viewer can highlight fitted sources with its **Spectral fit** overlay.
Under **Data Access → Main Catalog Downloads**, users can download the full FITS catalog and the
separate SQLite spectral-fit supplement, or a full CSV with BPT, IR-AGN wedge/line, and NBURSTS-file
fields. **Search Sources** searches the complete FITS catalog by name, RA/Dec and luminosity/redshift bounds,
with grouped AGN (IR wedge, IR line, or optical BPT AGN), star-forming, composite, and LINER filters,
plus Type 1-candidate / not-Type-1 filtering from `type1_candidate` and NBURSTS-file filtering.
Long form search exposes lower/upper bounds for every
scalar numeric FITS column and an expanded results table with all base-catalog and spectral metadata fields.
The standard result columns can be sorted individually.

## How it links with the rest of the site
* Menu: **Data Access → Search Sources (sign in)**.
* The home page places the catalog search beneath the sky viewer for signed-in users; visitors who are signed out see a sign-in prompt instead.
* Source search covers all rows in `CSC_AGN_prepared.fits`; luminosity and redshift bounds filter the results.

## Public sky viewer and sign-in boundary
The sky viewer and source positions remain public. For visitors who are not signed in, `/api/data`
returns only source row IDs and sky coordinates; names, flags, and catalogue columns are returned
only to signed-in users. Clicking a marker opens the sign-in flow and returns to that source page
after a successful login. The main catalog download page at `/data_access/download`, the FITS file
at `/data_access/download/catalog`, and its spectral-fit supplement are sign-in protected.
