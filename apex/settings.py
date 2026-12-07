"""Настройки проекта APEX — интернет-магазин автотюнинга с собственной CRM.

Всё, что отличается между ноутбуком разработчика и боевым сервером, задаётся переменными окружения (APEX_*).
APEX_ENV=production включает строгий режим: без настоящих секретов приложение не запустится, DEBUG выключен,
cookies только по HTTPS. Полный список переменных — в .env.example и docs/deploy.md."""
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None):
    return os.environ.get(f"APEX_{name}", default)


def env_bool(name, default=False):
    return env(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


def env_list(name, default=""):
    return [item.strip() for item in env(name, default).split(",") if item.strip()]


ENV = env("ENV", "development")
PRODUCTION = ENV == "production"

DEV_SECRET = "dev-insecure-change-me"
SECRET_KEY = env("SECRET_KEY", DEV_SECRET)
DEBUG = env_bool("DEBUG", default=not PRODUCTION)
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")  # https://apex.ru — нужен за прокси и при смене домена
SITE_URL = env("SITE_URL", "http://127.0.0.1:8000").rstrip("/")  # для ссылок в письмах

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django.contrib.sitemaps",
    "core",
    "cars",
    "catalog",
    "customers",
    "orders",
    "crm",
    "api",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "core.middleware.AttributionMiddleware",
]

ROOT_URLCONF = "apex.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.shop",
            ],
        },
    },
]

WSGI_APPLICATION = "apex.wsgi.application"

def database_from_url(url):
    """postgres://user:pass@host:5432/name или sqlite:///path — без сторонних пакетов."""
    parsed = urlparse(url)
    if parsed.scheme == "sqlite":
        # timeout: ждать снятия блокировки вместо мгновенного «database is locked»
        # при параллельных запросах приложения (push/register + bootstrap + корзина).
        return {
            "ENGINE": "django.db.backends.sqlite3", "NAME": unquote(parsed.path[1:]) or BASE_DIR / "db.sqlite3",
            "OPTIONS": {"timeout": 20},
        }
    if parsed.scheme in ("postgres", "postgresql"):
        return {
            "ENGINE": "django.db.backends.postgresql", "NAME": unquote(parsed.path[1:]),
            "USER": unquote(parsed.username or ""), "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "", "PORT": str(parsed.port or ""),
            "CONN_MAX_AGE": int(env("DB_CONN_MAX_AGE", "60")), "CONN_HEALTH_CHECKS": True,
        }
    raise ImproperlyConfigured(f"APEX_DATABASE_URL: неизвестная схема «{parsed.scheme}»")


DATABASES = {"default": database_from_url(env("DATABASE_URL", f"sqlite:///{BASE_DIR / 'db.sqlite3'}"))}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
AUTHENTICATION_BACKENDS = ["customers.auth.EmailBackend"]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "account"

LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = Path(env("STATIC_ROOT", BASE_DIR / "staticfiles"))
MEDIA_URL = "media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT", BASE_DIR / "media"))
# Явные права на загрузки: иначе они зависят от umask процесса, и nginx не может читать
# новые папки вида media/products/2026/11 (отдаёт 403).
FILE_UPLOAD_PERMISSIONS = 0o644
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o755

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Корзина гостя живёт в сессии 30 дней (FR05).
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30
SESSION_SAVE_EVERY_REQUEST = False

# Почта: в разработке письма печатаются в консоль; на сервере — SMTP из переменных окружения.
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend" if env("EMAIL_HOST")
                    else "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", "")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", default=EMAIL_PORT == 587)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", default=EMAIL_PORT == 465)
EMAIL_TIMEOUT = 15
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "APEX <noreply@apex.local>")
SERVER_EMAIL = DEFAULT_FROM_EMAIL
# Письмо уходит сразу после сохранения заказа (в том же запросе). На сервере лучше 0 и отдельный процесс
# `manage.py send_outbox --loop`: ответ клиенту не ждёт почтовый сервер, а сбои повторяются с паузами.
EMAIL_SEND_INLINE = env_bool("EMAIL_SEND_INLINE", default=not PRODUCTION)
OUTBOX_MAX_ATTEMPTS = 6

# Уведомления сотрудникам в Telegram (crm/telegram.py). API_BASE — адрес Bot API или ретранслятора:
# с российского сервера api.telegram.org недоступен напрямую.
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_API_BASE = env("TELEGRAM_API_BASE", "https://api.telegram.org")
TELEGRAM_BOT_USERNAME = env("TELEGRAM_BOT_USERNAME", "").lstrip("@")
# Бот пишет сюда, когда последний раз достучался до Telegram: CRM предупреждает, если связи нет.
TELEGRAM_STATUS_FILE = Path(env("TELEGRAM_STATUS_FILE", MEDIA_ROOT / ".telegram-status.json"))

# iOS APNs Push-уведомления (api/push.py). Без ключа работает локальный dev-режим через Outbox + sync.
APNS_KEY_PATH = env("APNS_KEY_PATH", "")
APNS_KEY_ID = env("APNS_KEY_ID", "")
APNS_TEAM_ID = env("APNS_TEAM_ID", "")
APNS_BUNDLE_ID = env("APNS_BUNDLE_ID", "ru.apexstyle.app")

# Ограничения вложений (FR09, FR19).
UPLOAD_IMAGE_MAX_BYTES = 8 * 1024 * 1024
LEAD_PHOTO_MAX_FILES = 5
LEAD_PHOTO_MAX_BYTES = 5 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# Платёжный провайдер. «mock» — встроенная тестовая страница оплаты, на боевом сервере запрещена:
# деньги по ней не списываются, а заказ отмечается оплаченным кнопкой.
PAYMENT_PROVIDER = env("PAYMENT_PROVIDER", "mock")
DEV_WEBHOOK_SECRET = "dev-webhook-secret"
PAYMENT_WEBHOOK_SECRET = env("PAYMENT_WEBHOOK_SECRET", DEV_WEBHOOK_SECRET)
ALLOW_MOCK_PAYMENTS = env_bool("ALLOW_MOCK_PAYMENTS", default=not PRODUCTION)  # 1 — только для стенда

MESSAGE_TAGS = {40: "error"}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    "loggers": {"django.db.backends": {"level": "WARNING"}},
}

if PRODUCTION:
    problems = []
    if SECRET_KEY == DEV_SECRET or len(SECRET_KEY) < 40:
        problems.append("APEX_SECRET_KEY — случайная строка от 40 символов")
    if PAYMENT_PROVIDER not in ("none", "mock"):
        problems.append(f"APEX_PAYMENT_PROVIDER: «{PAYMENT_PROVIDER}» не подключён в коде — пока только none (оплата по счёту)")
    if PAYMENT_PROVIDER == "mock" and not ALLOW_MOCK_PAYMENTS:
        problems.append(
            "APEX_PAYMENT_PROVIDER: тестовая оплата «mock» на боевом сервере запрещена — "
            "укажите none (оплата по счёту) или включите ALLOW_MOCK_PAYMENTS=1 осознанно"
        )
    if PAYMENT_PROVIDER != "none" and PAYMENT_WEBHOOK_SECRET == DEV_WEBHOOK_SECRET:
        problems.append("APEX_PAYMENT_WEBHOOK_SECRET — секрет из личного кабинета платёжного провайдера")
    if DEBUG:
        problems.append("APEX_DEBUG=0")
    if not set(ALLOWED_HOSTS) - {"localhost", "127.0.0.1", "[::1]"}:
        problems.append("APEX_ALLOWED_HOSTS — домен сайта, например apex.ru,www.apex.ru")
    if problems:
        raise ImproperlyConfigured("Боевой режим (APEX_ENV=production) не настроен: " + "; ".join(problems))

    # Проверка /healthz изнутри контейнера приходит на localhost.
    ALLOWED_HOSTS += [h for h in ("localhost", "127.0.0.1") if h not in ALLOWED_HOSTS]
    # За прокси (Caddy/nginx), который передаёт X-Forwarded-Proto.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = env_bool("SSL_REDIRECT", default=True)
    SECURE_REDIRECT_EXEMPT = [r"^healthz$"]
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(env("HSTS_SECONDS", str(60 * 60 * 24 * 30)))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("HSTS_SUBDOMAINS", default=False)
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    X_FRAME_OPTIONS = "DENY"
    ADMINS = [("APEX", a) for a in env_list("ADMIN_EMAILS")]  # письма о 500-х ошибках
