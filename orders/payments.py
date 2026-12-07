"""Оплата подтверждённого заказа через провайдера.

Сейчас подключён тестовый провайдер «mock», повторяющий поведение настоящего: платёж создаётся
на сервере по подтверждённой сумме, статус приходит подписанным уведомлением, а возврат
покупателя с платёжной страницы сам по себе ничего не оплачивает (FR07). Реальный провайдер
подключается реализацией тех же функций create_remote / fetch_remote_status.
"""
import hashlib
import hmac
import json
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from core.services import audit, format_rub, track
from customers.services import accrue_for_order, notify_order
from orders.models import MockProviderPayment, Order, OrderStatus, Payment, PaymentEvent, PaymentStatus


class PaymentError(Exception):
    pass


def sign(body: bytes) -> str:
    return hmac.new(settings.PAYMENT_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


# --- провайдер ------------------------------------------------------------------

def online_enabled():
    """Можно ли платить на сайте. В коде есть только тестовый провайдер «mock»; на боевом сервере он выключен,
    пока не подключён настоящий (APEX_PAYMENT_PROVIDER=none — оплата по счёту от менеджера)."""
    return settings.PAYMENT_PROVIDER == "mock" and settings.ALLOW_MOCK_PAYMENTS


def create_remote(payment, return_url):
    MockProviderPayment.objects.create(
        external_id=payment.external_id, amount=payment.amount,
        description=f"Оплата заказа {payment.order.number}", return_url=return_url,
    )
    return reverse("mock_provider", args=[payment.external_id])


def fetch_remote_status(external_id):
    remote = MockProviderPayment.objects.filter(external_id=external_id).first()
    return remote.status if remote else None


# --- магазин --------------------------------------------------------------------

def start_payment(order: Order, return_url: str) -> str:
    if not online_enabled():
        raise PaymentError("Онлайн-оплата пока не подключена — менеджер пришлёт реквизиты для оплаты")
    # Сверяем незавершённые платежи до выбора суммы: провайдер мог провести оплату, а уведомление потеряться.
    # Это делается вне транзакции ниже, чтобы найденная оплата не откатилась вместе с сообщением «уже оплачен».
    order = Order.objects.get(pk=order.pk)
    for pending in order.payments.filter(status=Payment.Status.PENDING):
        # Через абстракцию провайдера, а не напрямую через mock: при подключении реального
        # провайдера сверка потерянных уведомлений продолжит работать.
        remote = fetch_remote_status(pending.external_id)
        if remote is not None and remote != "pending":
            reconcile(pending)
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        amount = order.payable_amount - max(order.paid_amount, 0)
        if amount <= 0:
            raise PaymentError("Заказ уже оплачен")
        if not order.can_pay:
            raise PaymentError(
                "Заказ сейчас нельзя оплатить: он не подтверждён, предложение истекло или итог не окончательный"
            )
        payment = order.payments.filter(
            status=Payment.Status.PENDING, amount=amount, offer_version=order.offer_version
        ).first()
        if payment:
            remote = MockProviderPayment.objects.filter(external_id=payment.external_id).first()
            if remote and remote.status == "pending":
                return reverse("mock_provider", args=[payment.external_id])
        payment = Payment.objects.create(
            order=order, provider=settings.PAYMENT_PROVIDER, external_id=uuid.uuid4().hex,
            amount=amount, offer_version=order.offer_version,
        )
        audit(order, "payment_created", f"Платёж {format_rub(amount)}", payment=payment.external_id)
        return create_remote(payment, return_url)


def process_webhook(body: bytes, signature: str):
    """Проверенное серверное уведомление — единственное основание считать заказ оплаченным."""
    if not online_enabled():
        raise PaymentError("Онлайн-оплата отключена")
    if not hmac.compare_digest(sign(body), signature or ""):
        raise PaymentError("Неверная подпись уведомления")
    try:
        data = json.loads(body.decode())
        # Ожидаем объект: строка/список в теле не должны ронять обработчик TypeError.
        if not isinstance(data, dict):
            raise TypeError("уведомление должно быть объектом")
        event_id, event_type = data["event_id"], data["type"]
        external_id, amount = data["external_id"], int(data["amount"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PaymentError("Некорректное уведомление провайдера") from exc
    # Разбор закончен: ошибки внутри apply_event не выдаём за битое уведомление.
    return apply_event(event_id, event_type, external_id, amount, data)


@transaction.atomic
def apply_event(event_id, event_type, external_id, amount, payload):
    payment = Payment.objects.select_for_update().filter(external_id=external_id).first()
    try:
        with transaction.atomic():
            event = PaymentEvent.objects.create(payment=payment, event_id=event_id, event_type=event_type, payload=payload)
    except IntegrityError:
        return "duplicate"
    if payment is None:
        event.result = "unknown payment"
        event.save()
        return event.result
    if amount != payment.amount:
        event.result = "amount mismatch"
        event.save()
        audit(payment.order, "payment_mismatch", f"Сумма уведомления {amount} ≠ {payment.amount}")
        return event.result
    if event_type == "payment.succeeded" and payment.status != Payment.Status.SUCCEEDED:
        Order.objects.select_for_update().get(pk=payment.order_id)
        was_canceled = payment.status == Payment.Status.CANCELED
        payment.status = Payment.Status.SUCCEEDED
        payment.save()
        order = refresh_payment_status(payment.order)
        audit(order, "paid", f"Оплата {format_rub(amount)} подтверждена провайдером")
        track(None, "payment_confirmed", order_id=order.number, value=amount)
        notify_order(
            order,
            f"Оплата заказа {order.number} получена",
            format_rub(amount),
            event_key=f"order:{order.pk}:paid:{payment.pk}"[:80],
        )
        late = late_payment_reason(order, payment, was_canceled)
        if late:
            # Деньги пришли на самом деле — фиксируем их, но решение (подтвердить заново или вернуть) за менеджером.
            order.next_action_at = timezone.now()
            order.next_action_note = f"{late} — подтвердить заказ заново или вернуть {format_rub(amount)}"
            order.save(update_fields=["next_action_at", "next_action_note", "updated"])
            audit(order, "payment_late", order.next_action_note, payment=payment.external_id)
        event.result = "succeeded"
    elif event_type == "payment.failed" and payment.status == Payment.Status.PENDING:
        payment.status = Payment.Status.FAILED
        payment.save()
        event.result = "failed"
    else:
        event.result = "ignored"
    event.save()
    return event.result


def late_payment_reason(order, payment, was_canceled):
    """Почему поступившая оплата требует решения менеджера, или пустая строка, если всё штатно."""
    if order.status == OrderStatus.CANCELLED:
        return "Оплата пришла по отменённому заказу"
    if was_canceled or payment.offer_version != order.offer_version:
        return "Оплата пришла по устаревшему предложению"
    if order.status not in (OrderStatus.CONFIRMED, OrderStatus.PICKING, OrderStatus.READY):
        return "Оплата пришла по неподтверждённому заказу"
    return ""


@transaction.atomic
def refresh_payment_status(order):
    """Статус оплаты по фактически полученным деньгам — и вверх, и вниз: если менеджер поднял сумму оплаченного
    заказа, он снова «частично оплачен». Статусами после возврата управляет orders.services.refund."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.payment_status not in (PaymentStatus.REFUNDED, PaymentStatus.PARTIAL_REFUND):
        paid = order.received_amount
        if paid > 0:
            order.payment_status = PaymentStatus.PAID if paid >= order.payable_amount else PaymentStatus.PARTIAL
            order.save(update_fields=["payment_status", "updated"])
    accrue_for_order(order)
    return order


def reconcile(payment):
    """Сверка статуса у провайдера — на случай потерянного уведомления."""
    remote = fetch_remote_status(payment.external_id)
    if remote == "succeeded" and payment.status != Payment.Status.SUCCEEDED:
        return apply_event(f"reconcile:{payment.external_id}:succeeded", "payment.succeeded",
                           payment.external_id, payment.amount, {"source": "reconcile"})
    if remote == "failed" and payment.status == Payment.Status.PENDING:
        return apply_event(f"reconcile:{payment.external_id}:failed", "payment.failed",
                           payment.external_id, payment.amount, {"source": "reconcile"})
    return "in sync"


def mock_provider_complete(external_id, success: bool):
    """Тестовый провайдер: меняет своё состояние и отправляет магазину подписанное уведомление."""
    remote = MockProviderPayment.objects.get(external_id=external_id)
    if remote.status != "pending":
        return remote
    remote.status = "succeeded" if success else "failed"
    remote.save()
    body = json.dumps({
        "event_id": uuid.uuid4().hex,
        "type": "payment.succeeded" if success else "payment.failed",
        "external_id": external_id,
        "amount": remote.amount,
    }).encode()
    process_webhook(body, sign(body))
    return remote
