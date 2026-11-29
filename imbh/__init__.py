"""IMBH sample portal, mounted as a Flask blueprint inside the enhanced-CSC site.

    from imbh import init_imbh
    init_imbh(app)            # adds /imbh/... (protected routes require approval and sign-in)
"""
import os
import secrets

from . import common


def _secret_key():
    if os.environ.get("IMBH_SECRET_KEY"):
        return os.environ["IMBH_SECRET_KEY"]
    common.DATA.mkdir(parents=True, exist_ok=True)
    f = common.DATA / "secret_key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text()


def init_imbh(app, url_prefix="/imbh"):
    """Register the portal on `app`. Sets a session secret key if the app has none."""
    from .views import bp
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _secret_key()
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    if os.environ.get("IMBH_HTTPS", "0") == "1":
        app.config["SESSION_COOKIE_SECURE"] = True
    app.config.setdefault("PERMANENT_SESSION_LIFETIME", 60 * 60 * 24 * 14)
    app.register_blueprint(bp, url_prefix=url_prefix)
