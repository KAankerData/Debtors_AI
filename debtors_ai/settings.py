"""Django settings for Debtors AI — the standalone accounts-receivable application.

Split out of Stock AI on 2026-08-12. Runs on its **own database for now**; the stated
destination is a centralized database shared with the other Pegasus apps, so see
`STOCK_GATEWAY` below — that one setting is what the merge turns over.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(key, default=None):
    return os.environ.get(key, default)


SECRET_KEY = _env("SECRET_KEY", "django-insecure-dev-key-debtors-ai-change-me-in-prod")
DEBUG = str(_env("DEBUG", "True")).lower() in ("1", "true", "yes", "on")
ALLOWED_HOSTS = ["*"] if DEBUG else (_env("ALLOWED_HOSTS", "") or "").split(",")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    # Tenancy + auth. Team ids are the SAME integers Stock AI uses — debtors never
    # mints its own tenants, or the centralized-database merge would collide.
    "accounts",
    # Shared presentation plumbing carried over from Stock AI (grid, pagination,
    # sorting, the nav tags, the base and print shells).
    "core",
    # The domain.
    "debtors",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "accounts.middleware.CurrentTeamMiddleware",
]

ROOT_URLCONF = "debtors_ai.urls"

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
                "debtors_ai.context_processors.report_range",
                "debtors_ai.context_processors.unissued_banner",
            ],
        },
    },
]

WSGI_APPLICATION = "debtors_ai.wsgi.application"

# Its own database — for now. At the merge this becomes the shared one and the schema
# is imported into it; see docs/debtors-standalone-separation.md §0 and §7.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}
if _env("DATABASE_URL"):                     # Postgres in anything but local dev
    import dj_database_url                   # pragma: no cover

    DATABASES["default"] = dj_database_url.parse(_env("DATABASE_URL"))

AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "customer_list"
LOGOUT_REDIRECT_URL = "login"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
]

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Africa/Johannesburg"        # must match Stock AI, or dates disagree
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# The link to Stock AI
#
# ONE setting decides how debtors reaches the stock system, and it is the hinge the
# whole separation turns on:
#
#   stocklink.http.HttpStockGateway    separate databases  → REST over the token API
#   stocklink.direct.DirectStockGateway centralized database → in-process, same
#                                       transaction (the stated destination)
#   stocklink.fake.FakeStockGateway    tests, and clicking around with no Stock AI
#
# Nothing in the domain may import an implementation directly — call
# `stocklink.base.get_gateway()`. See stocklink/base.py for why.
# ---------------------------------------------------------------------------
STOCK_GATEWAY = _env("STOCK_GATEWAY", "stocklink.http.HttpStockGateway")
STOCK_API_BASE_URL = _env("STOCK_API_BASE_URL", "http://localhost:8000/api/v1/")
STOCK_API_TOKEN = _env("STOCK_API_TOKEN", "")

from django.contrib.messages import constants as message_constants  # noqa: E402

MESSAGE_TAGS = {
    message_constants.DEBUG: "secondary",
    message_constants.INFO: "info",
    message_constants.SUCCESS: "success",
    message_constants.WARNING: "warning",
    message_constants.ERROR: "danger",
}
