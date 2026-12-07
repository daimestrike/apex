"""Аутентификация мобильного API (Bearer-токен), ограничение частоты и разбор JSON-запросов.

API принимает только Bearer-токен: сессионная cookie сайта здесь игнорируется. Иначе эндпоинты без CSRF-защиты
(они csrf_exempt) работали бы от имени вошедшего на сайт человека.
"""
import json
import logging
from datetime import timedelta
from functools import wraps

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from api.models import AuthToken, hash_token
from core.consent import client_ip
from customers.models import Customer

logger = logging.getLogger(__name__)

# Токен, которым не пользовались столько дней, перестаёт действовать — приложение попросит войти снова.
TOKEN_IDLE_DAYS = 90


def parse_json(request):
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def resolve_token_user(request):
    """Если передан Authorization: Bearer <token>, подставляет пользователя в request.user."""
    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("Bearer "):
        return None
    raw = auth_header[7:].strip()
    if not raw:
        return None
    token_obj = AuthToken.objects.select_related("user").filter(token=hash_token(raw), user__is_active=True).first()
    if token_obj is None:
        return None
    user = token_obj.user
    expired = token_obj.last_used and timezone.now() - token_obj.last_used > timedelta(days=TOKEN_IDLE_DAYS)
    # Смена или сброс пароля закрывает все входы из приложения: токен помнит «отпечаток» пароля на момент входа.
    if expired or token_obj.password_hash != user.get_session_auth_hash():
        token_obj.delete()
        return None
    request.user = user
    request.auth_token = token_obj
    AuthToken.objects.filter(pk=token_obj.pk).update(last_used=timezone.now())
    return user


def throttled(request, key, limit, window, extra=""):
    """Не больше limit запросов за window секунд с одного IP (и, если задано, на один extra — например, email).
    У приложения нет cookie сессии, поэтому считаем по адресу, а не по посетителю, как формы сайта."""
    ident = f"{client_ip(request)}|{extra}".lower()
    cache_key = f"api-rl:{key}:{ident}"
    if cache.add(cache_key, 1, window):
        return False
    try:
        return cache.incr(cache_key) > limit
    except ValueError:  # запись успела истечь
        cache.set(cache_key, 1, window)
        return False


def too_many():
    return JsonResponse({"error": "Слишком много попыток — подождите несколько минут"}, status=429)


def get_api_customer(request):
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    customer = Customer.objects.filter(user=user).first()
    if customer is None:
        # Email не подтверждаем автоматически: подтверждённый адрес открывает гостевые заказы на этот email.
        customer = Customer.objects.create(
            user=user,
            name=user.get_full_name() or user.first_name or user.email or user.username,
            email=user.email or "",
        )
    return customer


def api_view(methods=None, require_auth=False):
    allowed = [m.upper() for m in (methods or ["GET"])]

    def decorator(view_func):
        @csrf_exempt
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if request.method == "OPTIONS":
                resp = JsonResponse({}, status=200)
                return _cors_headers(resp)
            if request.method not in allowed:
                return _cors_headers(JsonResponse({"error": "Метод не поддерживается"}, status=405))
            request.user = AnonymousUser()  # только Bearer-токен, см. docstring модуля
            resolve_token_user(request)
            if require_auth and not getattr(request.user, "is_authenticated", False):
                return _cors_headers(JsonResponse({"error": "Требуется авторизация"}, status=401))
            try:
                resp = view_func(request, *args, **kwargs)
            except (ValueError, TypeError, ValidationError) as exc:
                # Мусор в числовых полях («abc» вместо id, количества, года) — ошибка запроса, а не сервера.
                logger.warning("API %s %s: некорректные данные: %s", request.method, request.path, exc)
                resp = JsonResponse({"error": "Некорректные данные в запросе"}, status=400)
            return _cors_headers(resp)

        return wrapped

    return decorator


def _cors_headers(response):
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Idempotency-Key"
    response["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
    return response
