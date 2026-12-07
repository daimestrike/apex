"""Жизненный цикл заказа: создание, подтверждение, резерв, исполнение, отмена, возврат."""
import contextlib
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.utils import timezone

from catalog.models import Product, SaleMode
from core.models import DeliveryMethod, ShopSettings
from core.services import audit, format_rub, queue_email, track
from crm import telegram
from customers.models import Customer
from customers.services import accrue_for_order, notify_order, reverse_for_refund
from orders.models import (
    Order, OrderItem, OrderStatus, Payment, PaymentStatus, PaymentTerms, Refund, RefundItem,
)


class OrderError(Exception):
    pass


ACTIVE = (OrderStatus.NEW, OrderStatus.CHECKING, OrderStatus.CONFIRMED, OrderStatus.PICKING, OrderStatus.READY)


def resolve_customer(request, name, phone, email, city):
    """Зарегистрированный — его карточка. Гость — карточка из этого же браузера, иначе новая.

    Автоматически по одному совпадению телефона не объединяем: дубликаты предлагаются сотруднику.
    """
    from customers.services import get_customer

    customer = get_customer(request)
    if customer:
        changed = False
        if not customer.phone:
            customer.phone, changed = phone, True
        if not customer.city_id and city:
            customer.city, changed = city, True
        if changed:
            customer.save()
        return customer
    guest_id = request.session.get("guest_customer_id")
    if guest_id:
        customer = Customer.objects.filter(pk=guest_id, user__isnull=True, phone=phone).first()
        if customer:
            return customer
    customer = Customer.objects.create(name=name, phone=phone, email=email, city=city)
    request.session["guest_customer_id"] = customer.pk
    return customer


def _owns_order(request, order):
    from customers.services import get_customer

    customer = get_customer(request)
    if customer is not None:
        return order.customer_id == customer.pk
    guest_id = request.session.get("guest_customer_id")
    if guest_id is not None and order.customer_id == guest_id:
        return True
    return order.number in request.session.get("my_orders", [])


@transaction.atomic
def create_order(request, data, summary, idempotency_key):
    """Создаёт заказ из пересчитанной сервером корзины. Повторный запрос возвращает тот же заказ."""
    if not idempotency_key or len(idempotency_key) > 64:
        raise OrderError("Некорректный ключ идемпотентности")
    existing = Order.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        if not _owns_order(request, existing):
            raise OrderError("Ключ идемпотентности уже использован. Обновите страницу и попробуйте снова.")
        return existing, False
    if summary.is_empty:
        raise OrderError("Корзина пуста")
    if summary.has_blockers:
        raise OrderError("В корзине есть позиции, которые нельзя заказать")
    if summary.price_changes and not data.get("accept_prices"):
        raise OrderError("Цена изменилась — подтвердите новый итог")

    city = data.get("city")
    quote = summary.quote
    customer = resolve_customer(request, data["name"], data["phone"], data.get("email", ""), city)
    attribution = request.session.get("attribution", {})
    version = data.get("version")
    order = Order(
        idempotency_key=idempotency_key,
        customer=customer,
        name=data["name"], phone=data["phone"], email=data.get("email", ""), comment=data.get("comment", ""),
        version=version, car_label=version.full_name if version else "",
        city=city, city_name=city.name if city else "",
        delivery_method=data["delivery_method"],
        address=data.get("address", "") if data["delivery_method"] == DeliveryMethod.COURIER else "",
        recipient=data.get("recipient", ""),
        delivery_cost=quote.cost if quote else None,
        delivery_is_final=bool(quote and quote.is_final),
        delivery_payer=quote.payer if quote else "shop",
        delivery_carrier=quote.carrier if quote else "",
        delivery_note=quote.note if quote else "",
        loyalty_percent=summary.loyalty_percent,
        utm_source=attribution.get("utm_source", ""), utm_medium=attribution.get("utm_medium", ""),
        utm_campaign=attribution.get("utm_campaign", ""), landing_url=attribution.get("landing_url", ""),
        referrer=attribution.get("referrer", ""),
    )
    from customers.models import DiscountRule

    if summary.loyalty_percent:
        order.discount_rule_version = DiscountRule.get().version
    try:
        with transaction.atomic():
            order.save()
    except IntegrityError:
        existing = Order.objects.get(idempotency_key=idempotency_key)
        if not _owns_order(request, existing):
            raise OrderError("Ключ идемпотентности уже использован. Обновите страницу и попробуйте снова.")
        return existing, False

    from catalog.services import compat_for
    from cars.selection import CarSelection

    order_selection = None
    if version:
        order_selection = CarSelection(version.body.model.brand, version.body.model, version.body, version)
    for line in summary.lines:
        product = line.product
        compat = line.compat
        if compat is None and order_selection:
            compat = compat_for(product, order_selection)
        OrderItem.objects.create(
            order=order, product=product, sku=product.sku, name=product.name,
            unit=product.get_unit_display(), sale_mode=product.sale_mode, lead_time=product.lead_time,
            qty=line.qty, base_price=line.priced.base_price, is_sale=line.priced.is_sale,
            discount_percent=line.priced.discount_percent, unit_price=line.priced.unit_price,
            line_total=line.total, warnings="\n".join(line.warnings),
            compat_status=compat["status"] if compat else OrderItem.Compat.UNKNOWN,
        )
    recalc(order)
    audit(order, "created", "Заказ создан на сайте", actor=request.user)
    track(request, "order_created", order_id=order.number, value=order.items_total)

    risky = order.items.filter(compat_status__in=[OrderItem.Compat.NOT_FIT, OrderItem.Compat.UNKNOWN])
    if risky.exists():
        from crm.models import Lead

        lead = Lead.objects.create(
            kind=Lead.Kind.COMPAT, customer=customer, name=order.name, phone=order.phone, email=order.email,
            city=city, version=version, car_text=order.car_label or "Не указан",
            task="Проверить совместимость: " + ", ".join(f"{i.sku} {i.name}" for i in risky),
            source_url=f"/order/{order.number}/", utm_source=order.utm_source, utm_campaign=order.utm_campaign,
        )
        order.lead = lead
        order.save(update_fields=["lead"])
    elif can_auto_confirm(order):
        with contextlib.suppress(OrderError):
            confirm_order(order, actor=None, note="Автоматическое подтверждение")

    queue_email(
        order.email, f"Заказ {order.number} принят",
        f"Здравствуйте, {order.name}!\n\nМы приняли заказ {order.number} на сумму {format_rub(order.items_total)} "
        f"(товары). {ShopSettings.get().response_promise}\n",
        related=f"order:{order.pk}",
    )
    notify_order(order, f"Заказ {order.number} принят", "Менеджер проверит наличие, совместимость и доставку.")
    telegram.notify_order(order)
    return order, True


def recalc(order):
    items = list(order.items.all())  # один запрос на обе суммы
    order.items_subtotal = sum((i.base_price or 0) * i.qty for i in items)
    order.items_total = sum(i.line_total for i in items)
    order.discount_total = max(order.items_subtotal - order.items_total, 0)
    order.save(update_fields=["items_subtotal", "items_total", "discount_total", "updated"])


def can_auto_confirm(order):
    if not ShopSettings.get().auto_confirm_enabled:
        return False
    if not order.is_total_final:
        return False
    for item in order.items.select_related("product"):
        if item.sale_mode != SaleMode.IN_STOCK or item.unit_price is None:
            return False
        if item.compat_status not in (OrderItem.Compat.CONFIRMED, OrderItem.Compat.UNIVERSAL):
            return False
    return True


# --- резерв -------------------------------------------------------------------

def _reserve(order):
    """Атомарный резерв: две подтверждённые продажи одного остатка невозможны."""
    for item in order.items.all():
        if item.sale_mode != SaleMode.IN_STOCK:
            continue
        updated = Product.objects.filter(pk=item.product_id, stock__gte=F("reserved") + item.qty).update(
            reserved=F("reserved") + item.qty
        )
        if not updated:
            raise OrderError(f"Недостаточно остатка для {item.sku}")
    order.reserved = True


def _release(order):
    if not order.reserved:
        return
    for item in order.items.all():
        if item.sale_mode == SaleMode.IN_STOCK:
            Product.objects.filter(pk=item.product_id, reserved__gte=item.qty).update(reserved=F("reserved") - item.qty)
    order.reserved = False


# --- переходы -------------------------------------------------------------------

@transaction.atomic
def confirm_order(order, actor, valid_hours=None, note=""):
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status not in (OrderStatus.NEW, OrderStatus.CHECKING):
        raise OrderError("Подтвердить можно только новый заказ или заказ на проверке")
    if order.delivery_cost is None or not order.delivery_is_final:
        raise OrderError("Сначала зафиксируйте стоимость доставки")
    if order.has_unpriced_items:
        raise OrderError("Есть позиции без цены")
    blocking = order.items.filter(compat_status__in=[OrderItem.Compat.NOT_FIT])
    if blocking.exists():
        raise OrderError("Есть несовместимые позиции — замените их или примите решение по совместимости")
    _reserve(order)
    settings = ShopSettings.get()
    hours = valid_hours or settings.offer_valid_hours
    order.status = OrderStatus.CONFIRMED
    order.confirmed_at = timezone.now()
    order.confirmed_until = timezone.now() + timedelta(hours=hours)
    if order.payment_status == PaymentStatus.NOT_ISSUED:
        order.payment_status = PaymentStatus.AWAITING
    order.save()
    audit(order, "confirmed", note or f"Подтверждён, предложение действует {hours} ч", actor=actor,
          total=order.payable_amount, offer_version=order.offer_version)
    pay_hint = "Можно оплатить заказ в личном кабинете или по ссылке из письма." if order.payment_terms == PaymentTerms.PREPAY else "Оплата при получении."
    notify_order(order, f"Заказ {order.number} подтверждён (версия {order.offer_version})", pay_hint)
    queue_email(order.email, f"Заказ {order.number} подтверждён",
                f"Итог к оплате магазину: {format_rub(order.payable_amount)}. {pay_hint}", related=f"order:{order.pk}")
    return order


@transaction.atomic
def reopen_for_changes(order, actor, reason):
    """Изменение после подтверждения требует повторного согласования (FR07)."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status in (OrderStatus.CONFIRMED, OrderStatus.PICKING, OrderStatus.READY):
        _release(order)
        order.status = OrderStatus.CHECKING
        order.offer_version += 1
        order.confirmed_until = None
        if order.payment_status == PaymentStatus.AWAITING:
            order.payment_status = PaymentStatus.NOT_ISSUED
        order.payments.filter(status=Payment.Status.PENDING).update(status=Payment.Status.CANCELED)
        order.save()
        audit(order, "reopened", reason, actor=actor, offer_version=order.offer_version)
    return order


EXPIRED_NOTE = "Срок предложения истёк — обновить условия и подтвердить заново"


def expire_offers(now=None):
    """Истёкшие неоплаченные предложения: резерв снимается, заказ возвращается менеджеру на переподтверждение.

    Без этого остаток оставался в резерве, пока менеджер не вспомнит о заказе. Перед снятием сверяем
    незавершённые платежи с провайдером — вдруг деньги пришли, а уведомление потерялось.
    Частично оплаченные заказы не трогаем: там решение за менеджером. Возвращает число заказов."""
    from orders.payments import reconcile

    now = now or timezone.now()
    due = Order.objects.filter(
        status=OrderStatus.CONFIRMED, payment_terms=PaymentTerms.PREPAY, payment_status=PaymentStatus.AWAITING,
        confirmed_until__lt=now,
    ).values_list("pk", flat=True)
    expired = 0
    for pk in list(due):
        for payment in Payment.objects.filter(order_id=pk, status=Payment.Status.PENDING):
            reconcile(payment)
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=pk)
            if not (order.status == OrderStatus.CONFIRMED and order.payment_status == PaymentStatus.AWAITING
                    and order.confirmed_until and order.confirmed_until < now):
                continue
            order = reopen_for_changes(order, None, "Срок предложения истёк, оплата не поступила — резерв снят")
            order.next_action_at, order.next_action_note = now, EXPIRED_NOTE
            order.save(update_fields=["next_action_at", "next_action_note", "updated"])
        notify_order(order, f"Срок предложения по заказу {order.number} истёк",
                     "Оплата не поступила, резерв снят. Менеджер обновит условия и пришлёт новое предложение.")
        queue_email(order.email, f"Срок предложения по заказу {order.number} истёк",
                    f"Здравствуйте, {order.name}!\n\nОплата по заказу {order.number} не поступила вовремя, "
                    "поэтому резерв товаров снят. Менеджер проверит наличие и пришлёт обновлённое предложение.\n",
                    related=f"order:{order.pk}")
        expired += 1
    return expired


def settle_after_change(order, actor=None):
    """После правки суммы заказа (позиции, доставка): статус оплаты — по фактическим деньгам.

    Подняли сумму оплаченного заказа — он снова «частично оплачен», клиент доплачивает разницу, отгрузки без неё нет.
    Снизили — переплату нужно вернуть: ставим менеджеру задачу."""
    from orders.payments import refresh_payment_status

    order = refresh_payment_status(order)
    over = order.paid_amount - order.payable_amount
    if over > 0:
        order.next_action_at = timezone.now()
        order.next_action_note = f"Переплата {format_rub(over)} — вернуть клиенту или согласовать доплату позиций"
        order.save(update_fields=["next_action_at", "next_action_note", "updated"])
        audit(order, "overpaid", order.next_action_note, actor=actor)
    return order


def set_status(order, status, actor, reason=""):
    if status not in OrderStatus.values:
        raise OrderError("Неизвестный статус заказа")
    if status == OrderStatus.CANCELLED:
        return cancel_order(order, actor, reason)
    if status == OrderStatus.CONFIRMED:
        return confirm_order(order, actor)
    allowed = {
        OrderStatus.CHECKING: (OrderStatus.NEW,),
        OrderStatus.PICKING: (OrderStatus.CONFIRMED,),
        OrderStatus.READY: (OrderStatus.PICKING, OrderStatus.CONFIRMED),
        OrderStatus.FULFILLED: (OrderStatus.READY,),
    }
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status not in allowed.get(status, ()):
            raise OrderError(f"Переход «{order.get_status_display()}» → «{OrderStatus(status).label}» недоступен")
        # По деньгам, а не по статусу: после возврата части позиций статус «частичный возврат», но остальное оплачено.
        if status in (OrderStatus.READY, OrderStatus.FULFILLED) and order.payment_terms == PaymentTerms.PREPAY \
                and (order.payment_status == PaymentStatus.REFUNDED or not order.fully_paid):
            raise OrderError("Отгрузка возможна после оплаты по согласованным условиям")
        old = order.status
        if status == OrderStatus.FULFILLED:
            for item in order.items.all():
                if item.sale_mode == SaleMode.IN_STOCK and order.reserved:
                    # Возвращённые до отгрузки позиции не уходят со склада: списываем только то, что реально отдаём.
                    shipped = max(item.qty - item.refunded_qty, 0)
                    Product.objects.filter(pk=item.product_id).update(
                        stock=Greatest(F("stock") - shipped, 0),
                        reserved=Greatest(F("reserved") - item.qty, 0),
                    )
            order.reserved = False
        order.status = status
        order.save()
        audit(order, "status", f"{OrderStatus(old).label} → {OrderStatus(status).label}", actor=actor)
    if status == OrderStatus.FULFILLED:
        accrue_for_order(order, actor)
        notify_order(order, f"Заказ {order.number} исполнен", "Спасибо за покупку!")
    return order


@transaction.atomic
def cancel_order(order, actor, reason):
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status in (OrderStatus.FULFILLED, OrderStatus.CANCELLED):
        raise OrderError("Заказ уже закрыт")
    if not reason:
        raise OrderError("Укажите причину отмены")
    _release(order)
    order.status = OrderStatus.CANCELLED
    order.cancel_reason = reason
    order.payments.filter(status=Payment.Status.PENDING).update(status=Payment.Status.CANCELED)
    order.save()
    audit(order, "cancelled", reason, actor=actor)
    track(None, "order_cancelled", order_id=order.number)
    notify_order(order, f"Заказ {order.number} отменён", reason)
    return order


def mark_paid_on_receipt(order, actor, amount):
    """Оплата при получении фиксируется сотрудником как отдельный платёж."""
    return mark_paid_manual(order, actor, amount, "cash")


MANUAL_METHODS = {"cash": "Оплата при получении", "invoice": "Оплата по счёту"}


def mark_paid_manual(order, actor, amount, method, document=""):
    """Деньги, полученные мимо сайта (наличные при получении, перевод по счёту), — отдельный платёж с отметкой
    сотрудника. Для перевода по счёту нужен номер платёжного документа, чтобы сверить с выпиской."""
    import uuid

    if method not in MANUAL_METHODS:
        raise OrderError("Неизвестный способ оплаты")
    if method == "invoice" and not document.strip():
        raise OrderError("Укажите номер платёжного поручения")
    if order.status == OrderStatus.CANCELLED:
        raise OrderError("Заказ отменён")
    payment = Payment.objects.create(
        order=order, provider=method, external_id=f"{method}-{uuid.uuid4().hex[:12]}", amount=amount,
        offer_version=order.offer_version, status=Payment.Status.SUCCEEDED,
    )
    from orders.payments import refresh_payment_status

    refresh_payment_status(order)
    note = f"{MANUAL_METHODS[method]} {format_rub(amount)}" + (f", документ {document.strip()}" if document.strip() else "")
    audit(order, "payment_manual", note, actor=actor)
    return payment


@transaction.atomic
def refund(order, quantities, reason, actor):
    """Возврат денег — отдельная операция; уменьшает накопленный оборот на возвращённые позиции."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    if not reason:
        raise OrderError("Укажите причину возврата")
    if order.payment_status not in (PaymentStatus.PAID, PaymentStatus.PARTIAL_REFUND, PaymentStatus.PARTIAL):
        raise OrderError("По заказу нет оплаты для возврата")
    rows = []
    for item in order.items.all():
        qty = quantities.get(item.pk, 0)
        if qty <= 0:
            continue
        if qty > item.qty - item.refunded_qty:
            raise OrderError(f"Нельзя вернуть больше, чем куплено: {item.sku}")
        rows.append((item, qty))
    if not rows:
        raise OrderError("Не выбраны позиции для возврата")
    amount = sum((item.unit_price or 0) * qty for item, qty in rows)
    if amount > order.paid_amount:
        raise OrderError(f"Возврат {format_rub(amount)} больше, чем получено по заказу: {format_rub(order.paid_amount)}")
    ref = Refund.objects.create(order=order, amount=amount, reason=reason, author=actor)
    for item, qty in rows:
        RefundItem.objects.create(refund=ref, order_item=item, qty=qty, amount=(item.unit_price or 0) * qty)
    fully = all(i.refunded_qty >= i.qty for i in order.items.all())
    order.payment_status = PaymentStatus.REFUNDED if fully else PaymentStatus.PARTIAL_REFUND
    order.save(update_fields=["payment_status", "updated"])
    reverse_for_refund(ref, actor)
    audit(order, "refund", f"Возврат {format_rub(amount)}: {reason}", actor=actor)
    track(None, "refund", order_id=order.number, value=amount)
    return ref
