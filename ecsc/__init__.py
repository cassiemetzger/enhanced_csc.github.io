"""Enhanced CSC account portal mounted as a Flask blueprint."""
import secrets

from . import common


def _secret_key():
    configured = common.setting(
        "ECSC_SECRET_KEY", "IMBH_SECRET_KEY", "PORTAL_SECRET_KEY"
    )
    if configured:
        return configured
    common.DATA.mkdir(parents=True, exist_ok=True)
    key_file = common.DATA / "secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)
    return key_file.read_text()


def init_ecsc(app, url_prefix="/ecsc"):
    """Register the ECSC portal and its protected account routes."""
    from .views import bp

    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = _secret_key()
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    if common.setting("ECSC_HTTPS", "IMBH_HTTPS", "PORTAL_HTTPS", default="0") == "1":
        app.config["SESSION_COOKIE_SECURE"] = True
    app.config.setdefault("PERMANENT_SESSION_LIFETIME", 60 * 60 * 24 * 14)
    app.register_blueprint(bp, url_prefix=url_prefix)
    app.cli.add_command(bp.cli, name="ecsc")
    app.cli.add_command(bp.cli, name="imbh")
