from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.urls import reverse

from cars import selection as car_selection
from customers.models import Customer, DiscountRule, GarageCar, LoyaltyEntry, Notification


def get_customer(request) -> Optional[Customer]:
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    return Customer.objects.filter(user=user).first()


def active_car(request):
    return car_selection.from_request(request)


# --- накопительная скидка (FR17) ------------------------------------------

def turnover(customer: Optional[Customer]) -> int:
    if customer is None:
        return 0
    return customer.loyalty_entries.aggregate(total=Sum("amount"))["total"] or 0


@dataclass
class LoyaltyState:
    rule: DiscountRule
    turnover: int
    percent: Decimal

    @property
    def is_program_active(self):
        return self.rule.is_effective

    @property
    def reached(self):
        return self.turnover >= self.rule.threshold

    @property
    def remaining(self):
        return max(self.rule.threshold - self.turnover, 0)

    @property
    def progress(self):
        if not self.rule.threshold:
            return 100
        return min(int(self.turnover * 100 / self.rule.threshold), 100)


def loyalty_state(customer: Optional[Customer]) -> LoyaltyState:
    rule = DiscountRule.get()
    total = turnover(customer)
    percent = Decimal("0")
    # Порог включительный: от 1 000 000,00 ₽.
    if customer is not None and rule.is_effective and total >= rule.threshold:
        percent = rule.percent
    return LoyaltyState(rule, total, percent)


def accrue_for_order(order, actor=None):
    """Начисляет оборот за исполненный и оплаченный заказ. Повторный вызов ничего не добавит."""
    from orders.models import OrderStatus, PaymentStatus

    if order.status != OrderStatus.FULFILLED:
        return 0
    if order.payment_status not in (PaymentStatus.PAID, PaymentStatus.PARTIAL_REFUND):
        return 0
    created = 0
    for item in order.items.prefetch_related("refund_items"):
        # Позиции, возвращённые до исполнения, в оборот не идут (сторно для них не создаётся — нечего сторнировать).
        amount = (item.line_total or 0) - sum(r.amount for r in item.refund_items.all())
        if amount <= 0:
            continue
        try:
            with transaction.atomic():
                LoyaltyEntry.objects.create(
                    customer=order.customer, kind=LoyaltyEntry.Kind.ACCRUAL, amount=amount,
                    order=order, order_item=item, reason=f"Исполнен заказ {order.number}", author=actor,
                )
                created += 1
        except IntegrityError:
            continue
    return created


def reverse_for_refund(refund, actor=None):
    for refund_item in refund.items.all():
        accrued = LoyaltyEntry.objects.filter(order_item=refund_item.order_item, kind=LoyaltyEntry.Kind.ACCRUAL).exists()
        if not accrued:
            continue
        try:
            with transaction.atomic():
                LoyaltyEntry.objects.create(
                    customer=refund.order.customer, kind=LoyaltyEntry.Kind.REVERSAL, amount=-refund_item.amount,
                    order=refund.order, order_item=refund_item.order_item, refund_item=refund_item,
                    reason=f"Возврат по заказу {refund.order.number}", author=actor,
                )
        except IntegrityError:
            continue


# --- уведомления по гаражу (FR16) ------------------------------------------

def notify_garage(product, kind, event_key):
    """Одно сообщение на клиента, даже если товар подходит нескольким его машинам."""
    from catalog.models import Compatibility, Publication

    if product.publication != Publication.PUBLISHED:
        return 0
    flag = {"new": "notify_new", "stock": "notify_stock", "sale": "notify_sale"}[kind]
    version_ids = product.compatibility.filter(status__in=Compatibility.LISTED).values_list("version_id", flat=True)
    cars = (
        GarageCar.objects.filter(version_id__in=list(version_ids), notify=True, customer__user__isnull=False)
        .filter(**{f"customer__{flag}": True})
        .select_related("customer", "version__body__model")
    )
    by_customer = defaultdict(list)
    for car in cars:
        by_customer[car.customer].append(car)
    titles = {
        "new": f"Новый товар для вашей машины: {product.name}",
        "stock": f"Поступил в наличие: {product.name}",
        "sale": f"В распродаже: {product.name}",
    }
    created = 0
    for customer, customer_cars in by_customer.items():
        car_names = ", ".join(c.title for c in customer_cars)
        try:
            with transaction.atomic():
                notif = Notification.objects.create(
                    customer=customer, kind=kind, event_key=event_key, product=product,
                    title=titles[kind], cars=car_names,
                    body=f"Подходит: {car_names}. Цена и доступность перепроверяются при переходе к товару.",
                )
                created += 1
            from api.push import queue_push

            queue_push(
                customer, notif.title, notif.body,
                data={"type": "product", "slug": product.slug, "notification_id": notif.pk},
                related=f"notif:{notif.pk}",
            )
        except IntegrityError:
            continue  # повтор обработки события не создаёт дубль
    return created


def notify_order(order, title, body="", event_key=None):
    try:
        with transaction.atomic():
            notif = Notification.objects.create(
                customer=order.customer, kind=Notification.Kind.ORDER, order=order,
                event_key=(event_key or f"order:{order.pk}:{title}")[:80], title=title, body=body,
            )
        from api.push import queue_push

        queue_push(
            order.customer, title, body,
            data={"type": "order", "order_number": order.number, "notification_id": notif.pk},
            related=f"order:{order.pk}",
        )
    except IntegrityError:
        pass


def notification_link(notification):
    if notification.product_id:
        return notification.product.get_absolute_url()
    if notification.order_id:
        return reverse("account_order", args=[notification.order.number])
    return reverse("notifications")


# Этапы заявки, о которых сообщаем клиенту. Причину закрытия не показываем: это внутренняя заметка менеджера.
LEAD_STATUS_MESSAGES = {
    "in_progress": ("Заявка #{pk} в работе", "Менеджер подбирает детали и уточняет наличие"),
    "offer": ("Предложение по заявке #{pk} готово", "Менеджер подготовил расчёт — скоро свяжется с вами"),
    "agreement": ("Заявка #{pk} на согласовании", "Согласовываем состав, сроки и стоимость"),
    "won": ("По заявке #{pk} создан заказ", "Статус заказа — в разделе «Мои заказы»"),
    "closed": ("Заявка #{pk} закрыта", "Если вопрос остался — оставьте новую заявку в приложении"),
}


def notify_lead_status(lead):
    """Уведомление и push клиенту о смене этапа заявки в CRM. Повтор того же этапа не дублируется."""
    texts = LEAD_STATUS_MESSAGES.get(lead.status)
    customer = lead.customer
    if not texts or customer is None or not customer.user_id:
        return False
    title, body = (t.format(pk=lead.pk) for t in texts)
    try:
        with transaction.atomic():
            notif = Notification.objects.create(
                customer=customer, kind=Notification.Kind.ORDER, event_key=f"lead:{lead.pk}:{lead.status}"[:80],
                title=title, body=body, channel="crm",
            )
    except IntegrityError:
        return False
    from api.push import queue_push

    queue_push(
        customer, title, body,
        data={"type": "lead", "lead_id": lead.pk, "notification_id": notif.pk},
        related=f"lead:{lead.pk}",
    )
    return True


# --- удаление аккаунта (152-ФЗ, App Store Review Guideline 5.1.1(v)) ------------------------

DELETED_CUSTOMER_NAME = "Клиент удалил аккаунт"


def delete_account(customer: Customer) -> None:
    """Удаляет аккаунт клиента по его запросу.

    Удаляются вход (пользователь Django и его токены), профиль, адреса, гараж с проектами и историей,
    уведомления, push-устройства и корзины. Из заявок стираются имя, телефон и email. Заказы остаются со снимком
    контактов и адреса: это первичные документы, их требует хранить закон о бухучёте.
    Дубли, вручную объединённые с этой карточкой, обезличиваются так же.
    """
    from api.models import PushDevice
    from core.services import audit
    from crm.models import Lead
    from orders.models import Cart

    user = customer.user
    with transaction.atomic():
        cards = [customer, *Customer.objects.filter(merged_into=customer)]
        for card in cards:
            PushDevice.objects.filter(customer=card).delete()
            card.addresses.all().delete()
            for car in card.cars.all():
                if car.photo:
                    car.photo.delete(save=False)
                car.delete()
            card.notifications.all().delete()
            Cart.objects.filter(customer=card).delete()
            # update(), а не save(): смена контактов не этап заявки, клиенту ничего не уведомляем.
            Lead.objects.filter(customer=card).update(name=DELETED_CUSTOMER_NAME, phone="", email="")
            if card.avatar:
                card.avatar.delete(save=False)
            card.name = DELETED_CUSTOMER_NAME
            card.phone = ""
            card.email = ""
            card.email_confirmed = False
            card.is_partner = False
            card.notify_new = card.notify_stock = card.notify_sale = False
            card.user = None
            card.save()
        audit(customer, "account_deleted", "Клиент удалил аккаунт: личные данные удалены, заказы и заявки сохранены")
        if user is not None:
            PushDevice.objects.filter(user=user).delete()
            user.delete()
