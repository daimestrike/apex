"""Отправка iOS Push-уведомлений (APNs) через очередь Outbox.

Если на сервере заданы APEX_APNS_KEY_PATH, APEX_APNS_KEY_ID, APEX_APNS_TEAM_ID и APEX_APNS_BUNDLE_ID
(и установлен httpx/PyJWT для HTTP/2 APNs), уведомления уходят прямо в Apple Push Notification service.
В режиме локальной разработки отправка логируется и сохраняется как доставленная в Outbox, а iOS-приложение
подхватывает новые Notification-записи в реальном времени и показывает нативный iOS баннер.
"""
from __future__ import annotations

import json
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.models import Outbox

logger = logging.getLogger(__name__)


class PushError(Exception):
    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


def queue_push(customer, title: str, body: str = "", data: dict | None = None, related: str = ""):
    """Ставит push-уведомления в Outbox для всех активных iOS-устройств клиента."""
    if customer is None:
        return 0
    from api.models import PushDevice
    from core.services import deliver

    devices = list(PushDevice.objects.filter(customer=customer, is_active=True))
    if not devices:
        return 0
    # Счётчик на иконке приложения = непрочитанные уведомления на момент постановки в очередь.
    badge = customer.notifications.filter(read_at__isnull=True).count()
    payload = json.dumps({"body": body or "", "data": data or {}, "badge": badge}, ensure_ascii=False)
    queued = 0
    for device in devices:
        msg = Outbox.objects.create(
            channel="push",
            to=device.token,
            subject=(title or "APEX")[:255],
            body=payload,
            related=related[:60],
            next_attempt_at=timezone.now(),
        )
        if settings.EMAIL_SEND_INLINE:
            transaction.on_commit(lambda m=msg: deliver(m))
        queued += 1
    return queued


def send(message: Outbox):
    """Доставка одного push-сообщения из Outbox в APNs или dev-лог."""
    badge = None
    try:
        parsed = json.loads(message.body)
        alert_body = parsed.get("body", "")
        custom_data = parsed.get("data", {})
        badge = parsed.get("badge")
    except (ValueError, TypeError):
        alert_body = message.body
        custom_data = {}

    aps = {
        "alert": {"title": message.subject, "body": alert_body},
        "sound": "default",
        "thread-id": str(custom_data.get("type") or "apex"),
    }
    if isinstance(badge, int):
        aps["badge"] = badge
    apns_payload = {"aps": aps, **custom_data}

    key_path = getattr(settings, "APNS_KEY_PATH", "")
    key_id = getattr(settings, "APNS_KEY_ID", "")
    team_id = getattr(settings, "APNS_TEAM_ID", "")
    bundle_id = getattr(settings, "APNS_BUNDLE_ID", "ru.apexstyle.app")

    if key_path and key_id and team_id:
        _send_apns_http2(message.to, apns_payload, key_path, key_id, team_id, bundle_id)
    else:
        logger.info("APNs [dev] → %s… | %s: %s", message.to[:14], message.subject, alert_body)


# JWT провайдера живёт до часа, а Apple отвечает 429 TooManyProviderTokenUpdates, если менять его чаще раза в 20 минут.
_JWT_TTL_SECONDS = 40 * 60
_jwt_cache: dict[tuple, tuple[str, float]] = {}

# Ответы APNs, после которых токен устройства больше не годится: отключаем устройство и не повторяем отправку.
_DEAD_TOKEN_REASONS = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}


def _provider_token(key_path: str, key_id: str, team_id: str) -> str:
    import time

    import jwt

    cache_key = (key_path, key_id, team_id)
    cached = _jwt_cache.get(cache_key)
    now = time.time()
    if cached and now - cached[1] < _JWT_TTL_SECONDS:
        return cached[0]
    with open(key_path, encoding="utf-8") as fh:
        private_key = fh.read()
    token = jwt.encode({"iss": team_id, "iat": int(now)}, private_key, algorithm="ES256",
                       headers={"alg": "ES256", "kid": key_id})
    _jwt_cache[cache_key] = (token, now)
    return token


def _send_apns_http2(device_token: str, payload: dict, key_path: str, key_id: str, team_id: str, bundle_id: str):
    """Реальная отправка в Apple APNs по HTTP/2 с ES256 JWT (httpx[http2] + PyJWT[crypto], см. requirements-prod)."""
    from api.models import PushDevice

    try:
        import httpx
        import jwt  # noqa: F401 — проверяем наличие до запроса
    except ImportError as exc:
        raise PushError("Для боевого APNs установите httpx[http2] и PyJWT[crypto]", permanent=False) from exc

    device = PushDevice.objects.filter(token=device_token).first()
    if device is not None and not device.is_active:
        raise PushError("Устройство отключено от уведомлений", permanent=True)
    use_sandbox = device.sandbox if device else not settings.PRODUCTION
    host = "https://api.sandbox.push.apple.com" if use_sandbox else "https://api.push.apple.com"
    headers = {
        "authorization": f"bearer {_provider_token(key_path, key_id, team_id)}",
        "apns-topic": (device.bundle_id if device and device.bundle_id else bundle_id),
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    with httpx.Client(http2=True, timeout=10.0) as client:
        resp = client.post(f"{host}/3/device/{device_token}", headers=headers, json=payload)
    if resp.status_code == 200:
        return
    try:
        reason = resp.json().get("reason", "")
    except ValueError:
        reason = ""
    if resp.status_code == 410 or reason in _DEAD_TOKEN_REASONS:
        PushDevice.objects.filter(token=device_token).update(is_active=False)
        raise PushError(f"APNs {resp.status_code}: {reason or resp.text}", permanent=True)
    if reason in ("ExpiredProviderToken", "InvalidProviderToken"):
        _jwt_cache.clear()
    # 400 из-за самого сообщения (размер, формат) повтором не исправить.
    raise PushError(f"APNs {resp.status_code}: {reason or resp.text}", permanent=resp.status_code == 400)
