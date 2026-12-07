import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import AnalyticsEvent, AuditLog, City, DeliveryMethod, DeliveryPayer, DeliveryTariff, Outbox

logger = logging.getLogger(__name__)


# --- деньги ---------------------------------------------------------------

def rub_to_kop(value) -> Optional[int]:
    """'12 345,50' → 1234550. Пустое значение — None."""
    if value is None:
        return None
    text = str(value).replace(" ", "").replace(" ", "").replace(",", ".").replace("₽", "").strip()
    if not text:
        return None
    amount = (Decimal(text) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(amount)


def format_rub(kopecks) -> str:
    if kopecks is None:
        return ""
    value = int(kopecks)
    sign = "-" if value < 0 else ""
    rub, kop = divmod(abs(value), 100)
    text = f"{rub:,}".replace(",", "\u00a0")
    if kop:
        text += f",{kop:02d}"
    return f"{sign}{text}\u00a0₽"


def percent_of(amount: int, percent) -> int:
    return int((Decimal(amount) * Decimal(percent) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# --- телефон --------------------------------------------------------------

def normalize_phone(raw: str) -> Optional[str]:
    """Российский номер в формате +7XXXXXXXXXX или None, если номер неверный."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits[0] == "9":
        digits = "7" + digits
    else:
        return None
    if digits[1] not in "3489":
        return None
    return "+" + digits


def format_phone(phone: str) -> str:
    if not phone or len(phone) != 12:
        return phone or ""
    d = phone[2:]
    return f"+7 ({d[:3]}) {d[3:6]}-{d[6:8]}-{d[8:]}"


# --- журнал, аналитика, исходящие ------------------------------------------

def audit(obj, action, message="", actor=None, **data):
    user = actor if getattr(actor, "is_authenticated", False) else None
    return AuditLog.objects.create(
        actor=user,
        object_type=obj.__class__.__name__.lower(),
        object_id=str(obj.pk),
        action=action,
        message=message,
        data=data,
    )


def visitor_id(request) -> str:
    if not request.session.session_key:
        request.session.save()
    return hashlib.sha256(request.session.session_key.encode()).hexdigest()[:16]


def rate_limited(request, key, limit=5, window=600):
    """Ограничение частоты форм: не больше limit отправок за окно с одного посетителя."""
    cache_key = f"rl:{key}:{visitor_id(request)}"
    if cache.add(cache_key, 1, window):
        return limit <= 0
    try:
        count = cache.incr(cache_key)
    except ValueError:  # запись успела истечь между add и incr
        cache.set(cache_key, 1, window)
        return False
    return count > limit


def track(request, name, sku="", order_id="", lead_id="", **data):
    """Событие воронки. Персональные данные сюда не передаются (FR13)."""
    AnalyticsEvent.objects.create(
        name=name,
        visitor=visitor_id(request) if request is not None else "server",
        sku=sku or "",
        order_id=str(order_id or ""),
        lead_id=str(lead_id or ""),
        data=data,
    )


# Паузы между повторами: 1 мин, 5 мин, 15 мин, 1 ч, 4 ч. После OUTBOX_MAX_ATTEMPTS попыток письмо остаётся
# «Ошибкой» в CRM → «Очередь отправки», откуда его можно отправить вручную.
RETRY_MINUTES = [1, 5, 15, 60, 240]


def queue_email(to, subject, body, related=""):
    """Письмо сохраняется в очередь вместе с данными запроса и уходит только после фиксации транзакции:
    откат заказа не рассылает писем о нём, а сбой почты не откатывает заказ."""
    if not to:
        return None
    message = Outbox.objects.create(to=to, subject=subject, body=body, related=related, next_attempt_at=timezone.now())
    if settings.EMAIL_SEND_INLINE:
        transaction.on_commit(lambda: deliver(message))
    return message


def deliver(message: Outbox):
    message.attempts += 1
    try:
        if message.channel == "telegram":
            from crm.telegram import send as send_telegram

            send_telegram(message)
        elif message.channel == "push":
            from api.push import send as send_push

            send_push(message)
        else:
            send_mail(message.subject, message.body, None, [message.to])
    except Exception as exc:  # noqa: BLE001 — сбой отправки не теряет обращение — оно уже сохранено
        permanent = getattr(exc, "permanent", False)  # TelegramError: чат удалён или бот заблокирован
        message.last_error = str(exc)[:1000]
        if message.attempts < settings.OUTBOX_MAX_ATTEMPTS and not permanent:
            pause = RETRY_MINUTES[min(message.attempts, len(RETRY_MINUTES)) - 1]
            message.status = Outbox.Status.PENDING
            message.next_attempt_at = timezone.now() + timedelta(minutes=pause)
        else:
            message.status = Outbox.Status.FAILED
            message.next_attempt_at = None
            logger.error("Сообщение #%s (%s) не отправлено после %s попыток: %s", message.pk, message.channel, message.attempts, exc)
    else:
        message.status = Outbox.Status.SENT
        message.sent_at = timezone.now()
        message.next_attempt_at = None
        message.last_error = ""
    message.save()
    return message


def send_due(limit=50, now=None):
    """Отправить письма, у которых подошёл срок. Письмо «забирается» условным обновлением срока, поэтому два
    параллельных обработчика не отправят его дважды."""
    now = now or timezone.now()
    sent = 0
    due = (Outbox.objects.filter(Q(next_attempt_at__lte=now) | Q(next_attempt_at__isnull=True), status=Outbox.Status.PENDING)
           .order_by("next_attempt_at").values_list("pk", "next_attempt_at")[:limit])
    for pk, at in due:
        if not Outbox.objects.filter(pk=pk, status=Outbox.Status.PENDING, next_attempt_at=at).update(
            next_attempt_at=now + timedelta(minutes=10)
        ):
            continue
        message = Outbox.objects.filter(pk=pk).first()
        if message is None:  # запись удалили между выборкой и отправкой
            continue
        deliver(message)
        sent += message.status == Outbox.Status.SENT
    return sent


# --- город и доставка -------------------------------------------------------

def current_city(request) -> Optional[City]:
    city_id = request.session.get("city_id")
    if city_id:
        city = City.objects.filter(pk=city_id, is_active=True).first()
        if city:
            return city
    from customers.services import get_customer

    customer = get_customer(request)
    if customer and customer.city_id:
        return customer.city
    return None


@dataclass
class DeliveryQuote:
    method: str
    cost: Optional[int]  # None — «Рассчитает менеджер»
    is_final: bool
    payer: str
    carrier: str = ""
    note: str = ""

    @property
    def method_label(self):
        return DeliveryMethod(self.method).label

    @property
    def payer_label(self):
        return DeliveryPayer(self.payer).label

    @property
    def to_shop(self):
        return self.cost if (self.cost is not None and self.payer == DeliveryPayer.SHOP) else 0


def quote_delivery(city: Optional[City], method: str, products_with_qty) -> DeliveryQuote:
    """Предварительная стоимость доставки по городскому тарифу (FR08).

    Тариф не применяется, если у груза нет габаритов или он не проходит ограничения тарифа:
    крупногабарит не получает тариф мелкой посылки, вместо нуля — «Рассчитает менеджер».
    """
    if city is None:
        return DeliveryQuote(method, None, False, DeliveryPayer.SHOP, note="Укажите город")
    tariff = DeliveryTariff.objects.filter(city=city, method=method, is_active=True).first()
    if tariff is None:
        return DeliveryQuote(method, None, False, DeliveryPayer.SHOP, note="Рассчитает менеджер")
    total_g = 0
    for product, qty in products_with_qty:
        if method == DeliveryMethod.PICKUP:
            break
        if product.pack_weight_g is None or product.pack_length_cm is None:
            return DeliveryQuote(method, None, False, tariff.payer, tariff.carrier, "Нет габаритов — рассчитает менеджер")
        if tariff.max_weight_kg is not None and Decimal(product.pack_weight_g) / 1000 > tariff.max_weight_kg:
            return DeliveryQuote(method, None, False, tariff.payer, tariff.carrier, "Крупногабаритный груз — рассчитает менеджер")
        if tariff.max_length_cm is not None and product.pack_length_cm > tariff.max_length_cm:
            return DeliveryQuote(method, None, False, tariff.payer, tariff.carrier, "Крупногабаритный груз — рассчитает менеджер")
        # pack_weight_g — вес одного места; товар может занимать несколько мест (pack_places).
        total_g += product.pack_weight_g * max(product.pack_places or 1, 1) * max(qty or 1, 1)
    # Цена тарифа — за одно место. Если вся посылка тяжелее лимита места (десять деталей по 3 кг при лимите 20 кг),
    # в одно место она не уложится и фиксированная цена неверна.
    if method != DeliveryMethod.PICKUP and tariff.max_weight_kg is not None and Decimal(total_g) / 1000 > tariff.max_weight_kg:
        return DeliveryQuote(method, None, False, tariff.payer, tariff.carrier,
                             f"Тяжелее {tariff.max_weight_kg.normalize():f} кг на место — рассчитает менеджер")
    return DeliveryQuote(method, tariff.base_cost, tariff.is_final and tariff.base_cost is not None, tariff.payer,
                         tariff.carrier, tariff.note)


def available_methods(city: Optional[City]):
    if city is None:
        return []
    methods = list(DeliveryTariff.objects.filter(city=city, is_active=True).values_list("method", flat=True))
    order = [m.value for m in DeliveryMethod]
    return sorted(set(methods), key=order.index)


# --- изображения ------------------------------------------------------------------

ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}


def validate_image(upload, max_bytes=None):
    """Проверяет реальный тип файла и размер, а не расширение (FR19)."""
    from django.conf import settings
    from django.core.exceptions import ValidationError
    from PIL import Image, UnidentifiedImageError

    limit = max_bytes or settings.UPLOAD_IMAGE_MAX_BYTES
    if upload.size > limit:
        raise ValidationError(f"Файл «{upload.name}» больше {limit // (1024 * 1024)} МБ")
    try:
        upload.seek(0)
        with Image.open(upload) as img:
            fmt = img.format
            img.verify()
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValidationError(f"Файл «{upload.name}» повреждён или не является изображением") from exc
    finally:
        upload.seek(0)
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise ValidationError(f"Формат {fmt} не поддерживается — загрузите JPEG, PNG или WebP")
    return upload


# --- адреса страниц --------------------------------------------------------------

_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u",
     "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"],
))


def make_slug(text, max_length=170):
    from django.utils.text import slugify

    latin = "".join(_TRANSLIT.get(ch, ch) for ch in (text or "").lower())
    return slugify(latin)[:max_length].strip("-")
