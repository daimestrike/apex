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
                Notification.objects.create(
                    customer=customer, kind=kind, event_key=event_key, product=product,
                    title=titles[kind], cars=car_names,
                    body=f"Подходит: {car_names}. Цена и доступность перепроверяются при переходе к товару.",
                )
                created += 1
        except IntegrityError:
            continue  # повтор обработки события не создаёт дубль
    return created


def notify_order(order, title, body=""):
    try:
        with transaction.atomic():
            Notification.objects.create(
                customer=order.customer, kind=Notification.Kind.ORDER, order=order,
                event_key=f"order:{order.pk}:{title}"[:80], title=title, body=body,
            )
    except IntegrityError:
        pass


def notification_link(notification):
    if notification.product_id:
        return notification.product.get_absolute_url()
    if notification.order_id:
        return reverse("account_order", args=[notification.order.number])
    return reverse("notifications")
