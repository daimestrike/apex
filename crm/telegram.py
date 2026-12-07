"""Уведомления сотрудникам в Telegram: новые заказы и обращения с сайта.

Сообщения идут через общую очередь отправки (Outbox, channel="telegram"), поэтому сбой Telegram не теряет
уведомление. В сообщениях нет персональных данных покупателя (имени, телефона, email, адреса): Telegram —
иностранный сервис, а политика сайта обещает не передавать персональные данные за рубеж. Только номер,
сумма, позиции, город, способ получения и ссылка в CRM, где данные видны после входа.

Сотрудник подключает чат сам: в CRM он получает ссылку t.me/<бот>?start=<подписанный код>, бот проверяет код
и запоминает чат. Отключение — командой /stop или в CRM.
"""
import json
import logging
import os
from datetime import datetime, timedelta
import urllib.error
import urllib.request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import DeliveryMethod, Outbox
from core.services import audit, format_rub
from crm.models import TelegramChat
from crm.permissions import can_sales

logger = logging.getLogger(__name__)

LINK_SALT = "apex.telegram.link"
LINK_MAX_AGE = 24 * 3600


class TelegramError(Exception):
    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


def enabled():
    return bool(settings.TELEGRAM_BOT_TOKEN)


def api(method, http_timeout=15, **params):
    """Вызов Bot API. Токен в тексте ошибок не показывается."""
    url = f"{settings.TELEGRAM_API_BASE.rstrip('/')}/bot{settings.TELEGRAM_BOT_TOKEN}/{method}"
    request = urllib.request.Request(url, data=json.dumps(params).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=http_timeout) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode())
        except ValueError:
            raise TelegramError(f"Telegram: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise TelegramError(f"Telegram недоступен: {type(reason).__name__}") from None
    if not data.get("ok"):
        code = data.get("error_code")
        desc = data.get("description", "")
        # 403 — бота заблокировали или удалили из группы; из 400 постоянны только ошибки недоступного чата.
        dead_400 = ("chat not found", "user is deactivated", "bot was kicked", "bot was blocked", "chat_id is empty", "peer_id_invalid")
        permanent = code == 403 or (code == 400 and any(marker in desc.lower() for marker in dead_400))
        raise TelegramError(f"Telegram {code}: {desc}"[:300], permanent=permanent)
    return data.get("result")


# --- состояние связи -------------------------------------------------------------
# Бот (отдельный процесс) записывает в небольшой файл, когда последний раз достучался до Telegram и когда начались
# сбои. CRM читает его и предупреждает: иначе протухший сертификат ретранслятора незаметно отключает уведомления.

HEALTH_ALERT_AFTER = timedelta(minutes=15)
HEALTH_REFRESH = timedelta(minutes=5)


def _read_health():
    try:
        with open(settings.TELEGRAM_STATUS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_health(ok, error="", now=None):
    """Отметить успешный или неудачный запрос к Telegram. Файл переписывается только при смене состояния
    (и раз в несколько минут при успехе), чтобы не писать на диск каждые 50 секунд."""
    now = now or timezone.now()
    data = _read_health()
    if ok:
        last_ok = _parse(data.get("ok_at"))
        if not data.get("failing_since") and last_ok and now - last_ok < HEALTH_REFRESH:
            return
        data = {"ok_at": now.isoformat()}
    else:
        data.setdefault("failing_since", now.isoformat())
        data["error"] = str(error)[:200]
    path = settings.TELEGRAM_STATUS_FILE
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("Не удалось записать состояние Telegram: %s", exc)


def _parse(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def health(now=None):
    """None — всё в порядке или бот не настроен; иначе {"since": datetime, "error": str} — уведомления не уходят."""
    if not enabled():
        return None
    data = _read_health()
    since = _parse(data.get("failing_since"))
    if since and (now or timezone.now()) - since >= HEALTH_ALERT_AFTER:
        return {"since": since, "error": data.get("error", "")}
    return None


# --- подключение чата ----------------------------------------------------------

def link_code(user):
    """Код для ссылки t.me/<бот>?start=<код>: только A-Z a-z 0-9 _ -, не длиннее 64 символов."""
    return signing.TimestampSigner(salt=LINK_SALT).sign(str(user.pk)).replace(":", "-")


def user_from_code(code):
    parts = (code or "").split("-", 2)
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    try:
        pk = signing.TimestampSigner(salt=LINK_SALT).unsign(":".join(parts), max_age=LINK_MAX_AGE)
    except signing.BadSignature:
        return None
    user = get_user_model().objects.filter(pk=pk, is_active=True).first()
    return user if user and can_sales(user) else None


def link_urls(user):
    name = settings.TELEGRAM_BOT_USERNAME
    if not name:
        return None
    code = link_code(user)
    return {"private": f"https://t.me/{name}?start={code}", "group": f"https://t.me/{name}?startgroup={code}"}


def _chat_title(chat):
    if chat.get("title"):
        return chat["title"][:120]
    name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
    return (name or (f"@{chat['username']}" if chat.get("username") else "Личный чат"))[:120]


def connect(chat, user):
    obj, _ = TelegramChat.objects.update_or_create(
        chat_id=chat["id"], defaults={"title": _chat_title(chat), "kind": chat.get("type", "private")[:20],
                                      "user": user, "is_active": True, "confirmed": True})
    audit(obj, "telegram_connect", f"Telegram подключён: {obj.title}", actor=user)
    return obj


def add_by_id(chat_id, actor):
    """Администратор заранее разрешает чат по ID. Уведомления пойдут, когда в чате нажмут «Старт»."""
    obj, created = TelegramChat.objects.get_or_create(
        chat_id=chat_id, defaults={"user": actor, "is_active": True, "confirmed": False,
                                   "kind": "private" if chat_id > 0 else "group"})
    if not created and not obj.is_active:
        obj.is_active = True
        obj.save(update_fields=["is_active"])
    audit(obj, "telegram_add", f"Чат Telegram {chat_id} добавлен по ID", actor=actor)
    return obj, created


def known_chat_start(chat):
    """«Старт» без кода в чате, который администратор уже добавил по ID (или который раньше был подключён)."""
    obj = TelegramChat.objects.filter(chat_id=chat["id"]).first()
    if not obj:
        return None
    obj.title = _chat_title(chat)
    obj.kind = chat.get("type", obj.kind)[:20]
    obj.is_active = obj.confirmed = True
    obj.save(update_fields=["title", "kind", "is_active", "confirmed"])
    audit(obj, "telegram_connect", f"Telegram подключён: {obj.title}", actor=obj.user)
    return obj


def disconnect(chat_id, actor=None, why="Telegram отключён"):
    for obj in TelegramChat.objects.filter(chat_id=chat_id, is_active=True):
        obj.is_active = False
        obj.save(update_fields=["is_active"])
        audit(obj, "telegram_disconnect", why, actor=actor)


HELLO = ("Этот бот присылает сотрудникам APEX STYLE уведомления о новых заказах и заявках.\n"
         "Чтобы подключить чат, откройте CRM → «Уведомления в Telegram» и нажмите «Подключить».")


def handle_update(update):
    """Одно обновление из getUpdates. Возвращает текст ответа (или None) — его отправляет вызывающий."""
    member = update.get("my_chat_member")
    if member:
        if member.get("new_chat_member", {}).get("status") in ("left", "kicked"):
            disconnect(member["chat"]["id"], why="Бота удалили из чата или заблокировали")
        return None
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat")
    if not chat or not text.startswith("/"):
        return None
    command, _, arg = text.partition(" ")
    command = command.split("@", 1)[0].lower()
    if command == "/start":
        user = user_from_code(arg.strip())
        if user:
            connect(chat, user)
        elif not known_chat_start(chat):
            return HELLO if chat.get("type") == "private" or arg else None
        return ("Готово! Сюда будут приходить уведомления о новых заказах и заявках с сайта.\n"
                "Отключить — команда /stop или кнопка в CRM.")
    if command == "/stop":
        if TelegramChat.objects.filter(chat_id=chat["id"], is_active=True).exists():
            disconnect(chat["id"], why="Отключено командой /stop")
            return "Уведомления отключены. Подключить снова можно в CRM."
        return None
    if command == "/help" and chat.get("type") == "private":
        return HELLO
    return None


# --- отправка ------------------------------------------------------------------

def crm_url(name, pk):
    return settings.SITE_URL + reverse(name, args=[pk])


def queue(text, related="", chats=None, button=None):
    """Поставить сообщение в очередь для всех подключённых чатов (или для указанных)."""
    if not enabled():
        return []
    chats = list((chats if chats is not None else TelegramChat.objects.all()).filter(is_active=True, confirmed=True))
    body = json.dumps({"text": text, "button": button}, ensure_ascii=False)
    subject = text.split("\n", 1)[0][:255]
    created = [Outbox.objects.create(channel="telegram", to=str(c.chat_id), subject=subject, body=body,
                                     related=related, next_attempt_at=timezone.now()) for c in chats]
    if created and settings.EMAIL_SEND_INLINE:
        from core.services import deliver

        transaction.on_commit(lambda: [deliver(m) for m in created])
    return created


def send(message):
    """Отправка одного сообщения из очереди. Бросает TelegramError."""
    payload = json.loads(message.body)
    params = {"chat_id": int(message.to), "text": payload["text"], "disable_web_page_preview": True}
    if payload.get("button"):
        params["reply_markup"] = {"inline_keyboard": [[payload["button"]]]}
    try:
        api("sendMessage", **params)
    except TelegramError as exc:
        if exc.permanent:
            disconnect(int(message.to), why=f"Отключено после ошибки: {exc}")
        raise


def _items(items, limit=5):
    lines = [f"• {i.name} × {i.qty}" for i in items[:limit]]
    if len(items) > limit:
        lines.append(f"• … и ещё {len(items) - limit}")
    return lines


def notify_order(order):
    items = list(order.items.all())
    total = format_rub(order.items_total) if order.items_total else "цена по запросу"
    lines = [f"🛒 Новый заказ {order.number}", f"Товары: {total} · {len(items)} поз.", *_items(items)]
    city = order.city.name if order.city_id else order.city_name
    lines.append(" · ".join(filter(None, [city, DeliveryMethod(order.delivery_method).label
                                          if order.delivery_method in DeliveryMethod.values else ""])))
    if order.car_label:
        lines.append(f"Авто: {order.car_label}")
    if order.lead_id:
        lines.append("⚠️ Нужна проверка совместимости")
    url = crm_url("crm:order", order.pk)
    return queue("\n".join(filter(None, lines)), related=f"order:{order.pk}",
                 button={"text": "Открыть заказ в CRM", "url": url})


def notify_lead(lead):
    lines = [f"📩 Новое обращение #{lead.pk} · {lead.get_kind_display()}"]
    car = str(lead.version) if lead.version_id else lead.car_text
    if car:
        lines.append(f"Авто: {car[:100]}")
    if lead.sku:
        lines.append(f"Товар: {lead.sku}")
    if lead.garage_car_id:
        lines.append("Проект из гаража клиента")
    if lead.city_id:
        lines.append(f"Город: {lead.city.name}")
    url = crm_url("crm:lead", lead.pk)
    return queue("\n".join(lines), related=f"lead:{lead.pk}", button={"text": "Открыть обращение в CRM", "url": url})


def notify_partner(app):
    lines = [f"🤝 Заявка на сотрудничество #{app.pk}", f"{app.get_business_type_display()} · {app.city}"[:120]]
    url = crm_url("crm:partner", app.pk)
    return queue("\n".join(lines), related=f"partner:{app.pk}", button={"text": "Открыть заявку в CRM", "url": url})
