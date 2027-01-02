import os
import secrets
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DEBUG = os.getenv("CRESTONE_DEV") == "1"
SECRET_KEY = secrets.token_urlsafe(48) if DEBUG else os.environ["SECRET_KEY"]
ALLOWED_HOSTS = ["localhost", "127.0.0.1"] if DEBUG else os.environ["ALLOWED_HOSTS"].split(",")
WORKER_TOKEN = os.getenv("WORKER_TOKEN", "")
MUTED_ENGINES = {v.strip() for v in os.getenv("CRESTONE_MUTED_ENGINES", "").split(",") if v.strip()}
BLOCKED_PHRASES = [
    word
    for value in os.getenv("CRESTONE_BLOCKED_PHRASES", "").split(",")
    if (word := "".join(c for c in value.casefold() if c.isalnum()))
]
QUEUE_DRAIN_FILE = BASE / "var" / "queue-drain"
ROOT_URLCONF = "arena.urls"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "arena",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "builtins": ["arena.templatetags.ui"],
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "arena.views.navigation",
            ],
        },
    }
]
STATIC_URL = "/static/"
MEDIA_ROOT = Path(os.getenv("PACKAGE_DIR", BASE / "var" / "packages"))
FILE_UPLOAD_HANDLERS = ["arena.upload.PackageUploadHandler"]
FILE_UPLOAD_PERMISSIONS = 0o600
DATA_UPLOAD_MAX_NUMBER_FILES = 1
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATABASES = {
    "default": (
        {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE / "dev.sqlite3",
            "OPTIONS": {"transaction_mode": "IMMEDIATE"},
        }
        if DEBUG
        else {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ["PGDATABASE"],
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
        }
    )
}
TIME_ZONE = "UTC"
USE_TZ = True
LOGIN_URL = "/login/"
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "")
ADMIN_GITHUB_ID = os.getenv("CRESTONE_ADMIN_GITHUB_ID", "")
if DEBUG and not ADMIN_GITHUB_ID:
    admin_file = Path.home() / ".crestone" / "admin-github-id"
    if admin_file.is_file():
        ADMIN_GITHUB_ID = admin_file.read_text(encoding="ascii").strip()
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 86400
