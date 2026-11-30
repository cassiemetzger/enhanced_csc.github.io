"""Build a downloadable ZIP of the original NBURSTS FITS files."""
import argparse
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from . import common

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPECTRAL_DB = Path(os.environ.get(
    "CSC_AGN_SPECTRAL_DB",
    Path(os.environ.get("CSC_AGN_DATA_CACHE", PROJECT_ROOT / "data"))
    / "CSC_AGN_spectral_fits.sqlite",
))
DEFAULT_SPECTRA_DIR = Path(os.environ.get(
    "ECSC_NBURSTS_SPECTRA_DIR",
    common.SPECTRA_DIR,
))
if "ECSC_NBURSTS_SPECTRA_DIR" not in os.environ:
    for candidate in (
        common.SPECTRA_DIR,
        Path(__file__).resolve().parent / "data" / "spectra",
        PROJECT_ROOT / "data" / "release" / "spectra",
        PROJECT_ROOT / "data" / "spectra",
    ):
        if candidate.is_dir() and next(candidate.glob("nbursts*.fits"), None):
            DEFAULT_SPECTRA_DIR = candidate
            break
DEFAULT_OUTPUT = Path(os.environ.get(
    "CSC_AGN_NBURSTS_ARCHIVE",
    common.DATA / "release" / "nbursts_spectra.zip",
))


def build_archive(database, spectra_dir, output):
    database = Path(database)
    spectra_dir = Path(spectra_dir).resolve()
    output = Path(output)
    if not database.is_file():
        raise FileNotFoundError(f"Spectral-fit database not found: {database}")
    if not spectra_dir.is_dir():
        raise FileNotFoundError(f"NBURSTS spectra directory not found: {spectra_dir}")

    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT DISTINCT nbursts_file FROM spectral_fits "
            "WHERE nbursts_file IS NOT NULL AND trim(nbursts_file) != '' "
            "ORDER BY nbursts_file"
        ).fetchall()
    finally:
        connection.close()

    if not rows:
        raise ValueError(f"No NBURSTS files are referenced in {database}")

    source_files = []
    missing = []
    for (filename,) in rows:
        if (
            not isinstance(filename, str)
            or Path(filename).name != filename
            or not filename.lower().endswith(".fits")
        ):
            raise ValueError(f"Unsafe or unexpected NBURSTS filename in database: {filename!r}")
        source = spectra_dir / filename
        if not source.is_file() or source.resolve().parent != spectra_dir:
            missing.append(filename)
        else:
            source_files.append((source, f"spectra/{filename}"))
    if missing:
        examples = ", ".join(missing[:10])
        raise FileNotFoundError(
            f"{len(missing)} referenced NBURSTS file(s) are missing from {spectra_dir}; "
            f"examples: {examples}"
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as archive:
            for source, archive_name in source_files:
                archive.write(source, archive_name)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)

    return len(source_files), output.stat().st_size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=SPECTRAL_DB)
    parser.add_argument("--spectra-dir", type=Path, default=DEFAULT_SPECTRA_DIR)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    count, size = build_archive(args.database, args.spectra_dir, args.output)
    print(f"Wrote {args.output.resolve()}")
    print(f"  NBURSTS files: {count}")
    print(f"  ZIP size: {size:,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
