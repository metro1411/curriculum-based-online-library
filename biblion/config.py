"""Central configuration for Biblion.

Paths are relative to the project root, so the app starts from any working
directory. Secrets come only from the environment or a local ``.env`` file.
The institution is configuration: DIT is the default sample institution.
"""

import os
import secrets
from datetime import timedelta
from dotenv import load_dotenv

PACKAGE_DIR = os.path.abspath(os.path.dirname(__file__))
BASE_DIR = os.path.dirname(PACKAGE_DIR)

# Load variables from a .env file if present. This never overwrites
# variables that are already set in the real environment.
load_dotenv(os.path.join(BASE_DIR, ".env"))

DATA_DIR = os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
RESOURCE_UPLOAD_DIR = os.path.join(UPLOAD_DIR, "resources")
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")

# Local SQLite database. Installs from before the Biblion rename keep their file.
_LEGACY_DB_PATH = os.path.join(DATA_DIR, "smart_dit_archive.db")
DB_PATH = _LEGACY_DB_PATH if os.path.exists(_LEGACY_DB_PATH) else os.path.join(DATA_DIR, "biblion.db")


def _database_uri():
    """Use a managed Postgres database when DATABASE_URL is supplied.

    Local development remains zero-configuration with SQLite. The normalised
    psycopg URL works with Supabase and other hosted Postgres providers.
    """
    value = os.environ.get("DATABASE_URL", "").strip()
    if not value:
        return f"sqlite:///{DB_PATH}"
    if value.startswith("postgres://"):
        return "postgresql+psycopg://" + value[len("postgres://"):]
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value[len("postgresql://"):]
    return value


DATABASE_URI = _database_uri()
# Hosted Postgres: test connections before use, recycle before poolers drop
# them, fail fast (10 s) instead of hanging a worker when the database is down,
# notice dead connections through TCP keepalives, and skip server-side prepared
# statements, which transaction-mode poolers (Supabase port 6543) do not keep.
DATABASE_ENGINE_OPTIONS = (
    {"connect_args": {"timeout": 15}}
    if DATABASE_URI.startswith("sqlite")
    else {
        "pool_pre_ping": True, "pool_recycle": 280, "pool_size": 5, "max_overflow": 5, "pool_timeout": 15,
        "connect_args": {
            "connect_timeout": 10, "prepare_threshold": None, "application_name": "biblion",
            "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
        },
    }
)

def _get_or_create_secret_key():
    """Resolve the Flask secret key, preferring (in order):

    1. A real SECRET_KEY set in the environment / .env file (recommended for
       any real deployment).
    2. A key persisted on disk from a previous run, so logged-in sessions
       survive an app restart even if the user never configured .env.
    3. A freshly generated key, saved to disk for next time.
    """
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key

    os.makedirs(DATA_DIR, exist_ok=True)
    key_path = os.path.join(DATA_DIR, ".flask_secret_key")
    try:
        if os.path.exists(key_path):
            with open(key_path, "r", encoding="utf-8") as fh:
                existing = fh.read().strip()
            if existing:
                return existing
        new_key = secrets.token_hex(32)
        with open(key_path, "w", encoding="utf-8") as fh:
            fh.write(new_key)
        return new_key
    except OSError:
        # Filesystem not writable for some reason - fall back to an
        # in-memory-only key rather than crashing the app.
        return secrets.token_hex(32)


class Config:
    SECRET_KEY = _get_or_create_secret_key()

    SQLALCHEMY_DATABASE_URI = DATABASE_URI
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = DATABASE_ENGINE_OPTIONS

    MAX_CONTENT_LENGTH = 30 * 1024 * 1024  # 30 MB upload ceiling

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Sessions are intentionally long-lived only when a learner chooses
    # “remember me”; ordinary sessions remain browser-session scoped.
    PERMANENT_SESSION_LIFETIME = timedelta(days=14)
    REMEMBER_COOKIE_DURATION = timedelta(days=21)
    SESSION_REFRESH_EACH_REQUEST = True
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE

    ALLOWED_RESOURCE_EXTENSIONS = {"pdf", "docx", "pptx", "txt", "md", "mp4", "webm"}

    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
    # Gemini 3.5 Flash is the stable, current default for high-quality
    # teaching explanations, multi-step reasoning, and Google Search grounding.
    GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash").strip()
    GEMINI_MAX_OUTPUT_TOKENS = int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "4096"))
    # Google Search is used only for supplementary, module-scoped guidance
    # when lecturer material does not provide a confident answer.
    GEMINI_ENABLE_WEB_GROUNDING = os.environ.get("GEMINI_ENABLE_WEB_GROUNDING", "1") == "1"

    # Transactional email. Any standards-compliant SMTP provider can be used.
    # Question/claim notifications remain available in-app when email has not
    # yet been configured.
    SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
    SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "").strip()
    SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
    SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "1") == "1"
    SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "0") == "1"
    SMTP_TIMEOUT_SECONDS = int(os.environ.get("SMTP_TIMEOUT_SECONDS", "10"))
    MAIL_FROM = os.environ.get("MAIL_FROM", "").strip()
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")

    # When these values are configured, uploaded resources are kept in a
    # private Supabase Storage bucket instead of the web server's temporary
    # filesystem. Leave them unset for simple local development.
    SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    SUPABASE_STORAGE_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "resources").strip() or "resources"

    INITIAL_STUDENT_PASSWORD = os.environ.get("INITIAL_STUDENT_PASSWORD", "Student@123")
    INITIAL_LECTURER_PASSWORD = os.environ.get("INITIAL_LECTURER_PASSWORD", "Lecturer@123")

    # A one-time protected activation code is required before the first
    # department-head account can be created. Keep it only in Render's
    # environment variables, never in GitHub or a public form.
    HOD_ACTIVATION_CODE = os.environ.get("HOD_ACTIVATION_CODE", "").strip()
    # Signing up with a 9000 ID creates a Curriculum Administrator and needs
    # this code. When it is not set, the HOD activation code is used.
    ADMIN_ACTIVATION_CODE = os.environ.get("ADMIN_ACTIVATION_CODE", "").strip() or HOD_ACTIVATION_CODE
    # Publish the prospectus shipped in bundled_prospectus on first start.
    LOAD_BUNDLED_PROSPECTUS = os.environ.get("LOAD_BUNDLED_PROSPECTUS", "1") == "1"

    APP_NAME = "Biblion"
    APP_TAGLINE = "Course materials and a study assistant for your programme."
    AI_NAME = "Biblion AI"
    # The institution Biblion serves. DIT is the shipped sample; another
    # institution sets these variables and uploads its own prospectus.
    INSTITUTION = {
        "name": os.environ.get("INSTITUTION_NAME", "").strip() or "Dar es Salaam Institute of Technology",
        "short_name": os.environ.get("INSTITUTION_SHORT_NAME", "").strip() or "DIT",
        "country": os.environ.get("INSTITUTION_COUNTRY", "").strip() or "Tanzania",
        "regulator": os.environ.get("INSTITUTION_REGULATOR", "").strip() or "NACTVET",
        "level_name": os.environ.get("INSTITUTION_LEVEL_NAME", "").strip() or "NTA Level",
    }
    HOST = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
    PORT = int(os.environ.get("PORT", "5080"))
    APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
    IS_PRODUCTION = APP_ENV == "production"
    TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "0") == "1"
    PREFERRED_URL_SCHEME = "https"

    # --- SOMA integration (optional) -----------------------------------------
    # SOMA stays the authoritative source of official student records. No
    # official API contract has been provided yet, so the default adapter is
    # 'none' and the hub uses internally supplied academic context. Values are
    # only used when actually configured; nothing here is a real endpoint.
    SOMA_ADAPTER = os.environ.get("SOMA_ADAPTER", "none").strip().lower() or "none"
    SOMA_API_BASE_URL = os.environ.get("SOMA_API_BASE_URL", "").strip()
    SOMA_API_KEY = os.environ.get("SOMA_API_KEY", "").strip()
    SOMA_CLIENT_ID = os.environ.get("SOMA_CLIENT_ID", "").strip()
    SOMA_CLIENT_SECRET = os.environ.get("SOMA_CLIENT_SECRET", "").strip()
    SOMA_STUDENT_RECORD_PATH = os.environ.get("SOMA_STUDENT_RECORD_PATH", "").strip()
    SOMA_TIMEOUT_SECONDS = int(os.environ.get("SOMA_TIMEOUT_SECONDS", "10"))
    # DEMO only: JSON file of mock records for SOMA_ADAPTER=mock (ignored in production).
    SOMA_MOCK_DATA_FILE = os.environ.get("SOMA_MOCK_DATA_FILE", "").strip()

    # Flask-WTF CSRF protection is on globally; AJAX calls send the token via
    # the X-CSRFToken header (see static/js/main.js).
    WTF_CSRF_ENABLED = True



def ensure_directories():
    """Create every folder the app needs. Safe to call on every startup."""
    for path in (DATA_DIR, UPLOAD_DIR, RESOURCE_UPLOAD_DIR, INSTANCE_DIR):
        os.makedirs(path, exist_ok=True)
