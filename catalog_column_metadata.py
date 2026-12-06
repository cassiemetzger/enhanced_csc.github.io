"""Editable units for CSC_AGN_prepared.fits catalog columns."""

# Entries here override the FITS metadata and the estimates below. Use exact
# FITS column names. The current prepared FITS file has no TUNIT values.
COLUMN_UNITS = {
    "name": "--",
    "ra": "deg",
    "dec": "deg",
    "gal_l": "deg",
    "gal_b": "deg",
    "err_ellipse_r0": "arcsec",
    "err_ellipse_r1": "arcsec",
    "err_ellipse_ang": "deg",
    "significance": "--",
    "likelihood_class": "--",
    "var_flag": "--",
    "conf_flag": "--",
    "sat_src_flag": "--",
    "streak_src_flag": "--",
    "pileup_flag": "--",
    "flux_aper_b": "erg/cm2/s",
    "flux_aper_lolim_b": "erg/cm2/s",
    "flux_aper_hilim_b": "erg/cm2/s",
}

# Units for eCSC_spectral_information.fits (guessed from value ranges in
# CSC_AGN_nov16_out.txt; review the ones marked "guess").
SPECTRAL_FIT_UNITS = {
    "CSC_ID": "--",
    "RA": "deg",
    "DEC": "deg",
    "z": "--",
    "Lum_Xray": "erg/s",
    "XRAY_AGN": "--",
    "IR_AGN_wedge": "--",
    "IR_AGN_line": "--",
    "BPT_CLASS": "--",
    "OUTFLOW": "--",
    "BROAD": "--",
    # Black-hole masses (linear, not log) -- guess
    "MBH_halpha": "Msun", "E_MBH_halpha": "Msun",
    "MBH_hbeta": "Msun", "E_MBH_hbeta": "Msun",
    "MBH_MgII": "Msun", "E_MBH_MgII": "Msun",
    "MBH_CIV": "Msun", "E_MBH_CIV": "Msun",
    # Host-galaxy properties from the NBURSTS stellar fit -- guess
    "Mstar_g": "Msun",
    "M_g": "mag",
    "ML_g": "Msun/Lsun",
    "L_g": "Lsun",
    "EBV": "mag",
    "DL": "pc",
    "NBURSTS_file": "--",
    "FLAG0": "--", "FLAG1": "--", "FLAG2": "--",
    "FLAG3": "--", "FLAG4": "--", "FLAG5": "--",
    "FLAG0_DETAILED": "--", "FLAG2_DETAILED": "--",
}


def _spectral_fit_unit(column_name):
    """Units for eCSC_spectral_information.fits columns, or None if not one."""
    if column_name in SPECTRAL_FIT_UNITS:
        return SPECTRAL_FIT_UNITS[column_name]
    name = column_name[2:] if column_name.startswith("E_") else column_name
    if name in SPECTRAL_FIT_UNITS:
        return SPECTRAL_FIT_UNITS[name]
    if name.startswith("FWHM_"):
        return "km/s"
    # Emission-line fluxes: "<line>_NL", "<line>_OUT", "<line>_BL" (and E_ errors).
    # Fluxes are assumed to be in SDSS/DESI spectrum units -- guess
    if name.endswith(("_NL", "_OUT", "_BL")):
        return "10^-17 erg/cm2/s"
    return None


def _estimated_unit(column_name, numeric):
    spectral = _spectral_fit_unit(column_name)
    if spectral is not None:
        return spectral
    name = column_name.lower()
    for suffix in ("_lolim", "_hilim"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break

    if "ra_ivar" in name or "dec_ivar" in name:
        return "deg^-2"
    if (
        name in {"ra", "dec", "gal_l", "gal_b"}
        or name.endswith(("_ra", "_dec", "_glon", "_glat", "_elon", "_elat", "ramean", "decmean", "_ra_pm", "_dec_pm"))
        or "_ra_" in name or "_dec_" in name
    ):
        return "deg"
    if (
        any(token in name for token in ("separation", "sep_", "dist_arcsec", "pos_error"))
        or name.startswith("err_ellipse_r")
        or name.endswith(("_sigra", "_sigdec", "_sig_pos", "_sigradec"))
    ):
        return "arcsec"
    if name == "err_ellipse_ang":
        return "deg"
    if name.endswith(("_pmra", "_pmdec", "pmra", "pmdec")):
        return "mas/yr"
    if name.endswith(("_sigra_pm", "_sigdec_pm")):
        return "mas/yr"
    if name.endswith("_sigradec_pm"):
        return "(mas/yr)^2"
    if "parallax" in name:
        return "mas"
    if name.endswith("_mjd") or name == "sdss_mjd":
        return "day"
    if "mjd" in name:
        return "day"
    if "exptime" in name:
        return "s"
    if "vdisp" in name:
        return "km/s"
    if "spectroflux_ivar" in name or "calibflux_ivar" in name:
        return "(10^-17 erg/cm2/s/Angstrom)^-2"
    if "spectroflux" in name or "calibflux" in name:
        return "10^-17 erg/cm2/s/Angstrom"
    if name.startswith("desi_flux_ivar_"):
        return "nanomaggies^-2"
    if name.startswith("desi_flux_"):
        return "nanomaggies"
    if name.startswith("leg_dered_flux_"):
        return "nanomaggies"
    if name.startswith("flux_aper_") or name.startswith("flux_"):
        return "erg/cm2/s"
    if name.endswith("_kt"):
        return "keV"
    if name.endswith("_nh"):
        return "10^22 cm^-2"
    if name.endswith("_abund"):
        return "solar abundance"
    if name.endswith(("_ampl", "_norm")):
        return "--"
    if name.endswith(("_stat", "_rchi2", "rchi2", "_deltachi2")) or "deltachi2" in name:
        return "--"
    if any(token in name for token in (
        "prob", "_p_single", "_p_any", "_p_i", "bayesfactor", "dist_post",
        "rank_score", "qfperfect", "snr", "_sn_", "ivar", "maskbits",
        "warning", "warn", "flag", "clean", "agree", "f_best", "ext_flg", "sat",
        "ncat", "rhat", "sigma", "index", "gamma", "hard_", "_ratio",
        "norm_dz", "zcat_primary", "_agn", "agn_", "candidate",
        "flux_over_error",
    )):
        return "--"
    if (
        name.endswith(("_z", "_zerr", "_z_err"))
        or name in {"z", "rec_z", "agn_db_best_z_merged"}
    ):
        return "--"
    if any(token in name for token in (
        "mag", "mpro", "psfmag", "kronmag", "phot_g", "phot_bp",
        "phot_rp", "2mass", "glx_fuv", "glx_nuv", "msig",
    )):
        return "mag"
    if name.endswith(("_g_r", "_r_i", "_r_z", "_i_z", "_w1_w2")):
        return "mag"
    if name.startswith("ebv") or "_ebv" in name or name.startswith("ps_a_"):
        return "mag"
    if any(token in name for token in ("_z_all", "_phot_z", "_spec_z", "_best_z", "_z_origin")):
        return "--"
    if name.startswith("sdss_wise_"):
        return "mag"
    if name == "f_b_any":
        return "--"
    if name == "csc_b_lum":
        return "erg/s"
    if any(token in name for token in ("_id", "objid", "obid", "catalogid", "plate", "fiberid", "tileid")):
        return "--"
    if not numeric:
        return "--"
    return "Not specified (review)"


def unit_for_column(column_name, fits_unit, numeric):
    """Return user-supplied, FITS-provided, or clearly marked estimated units."""
    return (
        COLUMN_UNITS.get(column_name)
        or fits_unit
        or _estimated_unit(column_name, numeric)
    )