"""
Django settings for the Factory Floor Traffic & Bay Interlock System.

The system is intentionally dependency-light: Django, Django REST Framework and
the standard library. SQLite is the development database; every concurrency
primitive used here (row locks, atomic transactions, unique constraints) also
works on PostgreSQL. See README "Concurrency" for the honest differences.
"""

from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY", "dev-only-insecure-key-change-me-before-deploying"
)
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",")
    if h.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "apps.junctions",
    "apps.telemetry",
    "apps.traffic",
    "apps.controllers",
    "apps.audit",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        "OPTIONS": {
            # Wait instead of immediately failing when another writer holds
            # the SQLite write lock.
            "timeout": 20,
            # Django >= 5.1: BEGIN IMMEDIATE avoids the read->write upgrade
            # deadlock that causes "database is locked" under concurrency.
            "transaction_mode": "IMMEDIATE",
        },
        # Use a real file (not in-memory) for tests so WAL/busy_timeout
        # behave like production SQLite in the concurrency tests.
        "TEST": {"NAME": BASE_DIR / "test_db.sqlite3"},
    }
}

# PostgreSQL-ready configuration. Set DATABASE_URL-ish environment variables
# and switch with DJANGO_DB=postgres. Row locks (select_for_update) become
# real row-level locks there; see README.
if os.environ.get("DJANGO_DB") == "postgres":
    DATABASES["default"] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "factory_traffic"),
        "USER": os.environ.get("POSTGRES_USER", "factory"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
        "HOST": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
    "EXCEPTION_HANDLER": "apps.common.responses.api_exception_handler",
    "UNAUTHENTICATED_USER": None,
}

# ---------------------------------------------------------------------------
# Traffic domain defaults. Every value can be overridden per junction in the
# database; these are only defaults used when a junction is created.
# ---------------------------------------------------------------------------
TRAFFIC_DEFAULTS = {
    "yellow_seconds": 5,
    "all_red_seconds": 2,
    "min_green_seconds": 8,
    "max_green_seconds": 45,
    "manual_override_seconds": 120,
    "command_timeout_seconds": 15,
    "controller_offline_seconds": 30,
}

# The recovery grace window: a pending transition whose phase is overdue by
# more than this is treated as stale after a crash and rejected instead of
# being applied blindly.
TRAFFIC_RECOVERY_GRACE_SECONDS = 30

LOG_LEVEL = os.environ.get("DJANGO_LOG_LEVEL", "INFO")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "loggers": {
        "apps": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
    },
}
