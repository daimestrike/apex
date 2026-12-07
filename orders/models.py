import secrets

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone

from cars.models import BodyVersion
from catalog.models import Product
from core.models import City, DeliveryMethod, DeliveryPayer
from customers.models import Customer


class Cart(models.Model):
    """Гостевая или пользовательская корзина. Не резервирует склад (FR05)."""

    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    qty = models.PositiveIntegerField(default=1)
    version = models.ForeignKey(BodyVersion, null=True, blank=True, on_delete=models.SET_NULL)
    price_seen = models.BigIntegerField(null=True, blank=True)
    added = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        unique_together = [("cart", "product", "version")]


class OrderStatus(models.TextChoices):
    NEW = "new", "Новый"
    CHECKING = "checking", "Проверка"
    CONFIRMED = "confirmed", "Подтверждён"
    PICKING = "picking", "Комплектация"
    READY = "ready", "Готов к отгрузке"
    FULFILLED = "fulfilled", "Исполнен"
    CANCELLED = "cancelled", "Отменён"


class PaymentStatus(models.TextChoices):
    NOT_ISSUED = "not_issued", "Не выставлена"
    AWAITING = "awaiting", "Ожидается"
    PARTIAL = "partial", "Частично оплачено"
    PAID = "paid", "Оплачено"
    PARTIAL_REFUND = "partial_refund", "Частичный возврат"
    REFUNDED = "refunded", "Возврат"


class DeliveryStatus(models.TextChoices):
    NOT_ARRANGED = "not_arranged", "Не оформлена"
    AWAITING = "awaiting", "Ожидает передачи"
    HANDED = "handed", "Передана перевозчику"
    DELIVERED = "delivered", "Доставлена"
    PROBLEM = "problem", "Проблема"


class PaymentTerms(models.TextChoices):
    PREPAY = "prepay", "Предоплата 100%"
    ON_RECEIPT = "on_receipt", "Оплата при получении"


TEMP_NUMBER_PREFIX = "tmp-"  # 4 + 16 символов = max_length номера


class Order(models.Model):
    number = models.CharField(max_length=20, unique=True, blank=True)
    token = models.CharField(max_length=48, default=secrets.token_urlsafe, editable=False)
    idempotency_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders")

    name = models.CharField("Имя", max_length=120)
    phone = models.CharField("Телефон", max_length=20)
    email = models.EmailField("Email", blank=True)
    comment = models.TextField("Комментарий клиента", blank=True)

    version = models.ForeignKey(BodyVersion, null=True, blank=True, on_delete=models.PROTECT, verbose_name="Автомобиль")
    car_label = models.CharField("Автомобиль (снимок)", max_length=255, blank=True)

    city = models.ForeignKey(City, null=True, blank=True, on_delete=models.PROTECT)
    city_name = models.CharField("Город (снимок)", max_length=100, blank=True)
    delivery_method = models.CharField("Способ получения", max_length=20, choices=DeliveryMethod.choices)
    address = models.CharField("Адрес (снимок)", max_length=255, blank=True)
    recipient = models.CharField("Получатель", max_length=120, blank=True)
    delivery_cost = models.BigIntegerField("Стоимость доставки, коп.", null=True, blank=True)
    delivery_is_final = models.BooleanField("Доставка подтверждена", default=False)
    delivery_payer = models.CharField(max_length=20, choices=DeliveryPayer.choices, default=DeliveryPayer.SHOP)
    delivery_carrier = models.CharField("Перевозчик", max_length=100, blank=True)
    delivery_note = models.CharField("Комментарий по доставке", max_length=255, blank=True)

    items_subtotal = models.BigIntegerField("Товары без скидки", default=0)
    discount_total = models.BigIntegerField("Скидка", default=0)
    items_total = models.BigIntegerField("Товары итого", default=0)
    loyalty_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    discount_rule_version = models.PositiveIntegerField(null=True, blank=True)

    status = models.CharField(max_length=20, choices=OrderStatus.choices, default=OrderStatus.NEW)
    payment_status = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.NOT_ISSUED)
    delivery_status = models.CharField(
        max_length=20, choices=DeliveryStatus.choices, default=DeliveryStatus.NOT_ARRANGED
    )
    payment_terms = models.CharField(max_length=20, choices=PaymentTerms.choices, default=PaymentTerms.PREPAY)
    offer_version = models.PositiveIntegerField(default=1)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_until = models.DateTimeField(null=True, blank=True)
    reserved = models.BooleanField(default=False)
    cancel_reason = models.CharField(max_length=255, blank=True)

    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="managed_orders"
    )
    next_action_at = models.DateTimeField("Следующее действие", null=True, blank=True)
    next_action_note = models.CharField("Что сделать", max_length=255, blank=True)

    lead = models.ForeignKey("crm.Lead", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    source = models.CharField(max_length=40, default="site")
    utm_source = models.CharField(max_length=100, blank=True)
    utm_medium = models.CharField(max_length=100, blank=True)
    utm_campaign = models.CharField(max_length=100, blank=True)
    landing_url = models.CharField(max_length=500, blank=True)
    referrer = models.CharField(max_length=500, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]

    def __str__(self):
        return f"Заказ {self.number}"

    def save(self, *args, **kwargs):
        """Номер строится из PK, поэтому заказ сначала сохраняется с временным номером. Временный номер
        случайный: поле уникальное, и одинаковая заглушка у двух одновременных заказов дала бы IntegrityError,
        который create_order принял бы за повтор той же формы."""
        if not self.number:
            self.number = TEMP_NUMBER_PREFIX + secrets.token_hex(8)
        super().save(*args, **kwargs)
        if self.number.startswith(TEMP_NUMBER_PREFIX):
            self.number = f"A{timezone.localdate():%y}-{self.pk:05d}"
            super().save(update_fields=["number"])

    def get_absolute_url(self):
        return reverse("order_detail", args=[self.number]) + f"?t={self.token}"

    # --- суммы -----------------------------------------------------------
    @property
    def delivery_to_shop(self):
        if self.delivery_cost is None or self.delivery_payer != DeliveryPayer.SHOP:
            return 0
        return self.delivery_cost

    @property
    def payable_amount(self):
        """Сумма платежа магазину: товары + доставка, если её получает магазин."""
        return self.items_total + self.delivery_to_shop

    @property
    def full_cost(self):
        return self.items_total + (self.delivery_cost or 0)

    @property
    def is_total_final(self):
        return self.delivery_is_final and self.delivery_cost is not None and not self.has_unpriced_items

    @property
    def has_unpriced_items(self):
        return any(item.unit_price is None for item in self.items.all())

    @property
    def received_amount(self):
        """Сколько денег поступило всего, без учёта возвратов."""
        return sum(p.amount for p in self.payments.filter(status=Payment.Status.SUCCEEDED))

    @property
    def paid_amount(self):
        """Сколько денег у магазина сейчас: поступило минус возвращено."""
        return self.received_amount - sum(r.amount for r in self.refunds.all())

    @property
    def fully_paid(self):
        """Покрыта ли оплатой сумма заказа. Возврат части позиций этого не меняет: вернули ровно их стоимость."""
        return self.payable_amount > 0 and self.received_amount >= self.payable_amount

    @property
    def is_closed(self):
        return self.status in (OrderStatus.FULFILLED, OrderStatus.CANCELLED)

    @property
    def offer_expired(self):
        return bool(self.confirmed_until and self.confirmed_until < timezone.now())

    @property
    def can_pay(self):
        return (
            self.status in (OrderStatus.CONFIRMED, OrderStatus.PICKING, OrderStatus.READY)
            and self.payment_status in (PaymentStatus.AWAITING, PaymentStatus.PARTIAL)
            and self.payment_terms == PaymentTerms.PREPAY
            and self.is_total_final
            and not self.offer_expired
            and self.payable_amount > 0
        )


class OrderItem(models.Model):
    class Compat(models.TextChoices):
        CONFIRMED = "confirmed", "Подтверждена по каталогу"
        NEEDS_CHECK = "needs_check", "Требует проверки"
        NOT_FIT = "not_fit", "Не подходит"
        UNKNOWN = "unknown", "Нет данных"
        UNIVERSAL = "universal", "Универсальный товар"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, null=True, on_delete=models.PROTECT)
    sku = models.CharField(max_length=64)
    name = models.CharField(max_length=200)
    unit = models.CharField(max_length=20)
    sale_mode = models.CharField(max_length=20)
    lead_time = models.CharField(max_length=100, blank=True)
    qty = models.PositiveIntegerField()
    base_price = models.BigIntegerField(null=True, blank=True)
    is_sale = models.BooleanField(default=False)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    unit_price = models.BigIntegerField(null=True, blank=True)
    line_total = models.BigIntegerField(default=0)
    warnings = models.TextField(blank=True)
    compat_status = models.CharField(max_length=20, choices=Compat.choices, default=Compat.UNKNOWN)
    compat_reason = models.CharField(max_length=255, blank=True)
    compat_decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    compat_decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]

    @property
    def warning_list(self):
        return [w for w in self.warnings.splitlines() if w.strip()]

    @property
    def refunded_qty(self):
        return sum(r.qty for r in self.refund_items.all())


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает оплаты"
        SUCCEEDED = "succeeded", "Успешно"
        FAILED = "failed", "Неуспешно"
        CANCELED = "canceled", "Отменён"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payments")
    provider = models.CharField(max_length=30)
    external_id = models.CharField(max_length=64, unique=True)
    amount = models.BigIntegerField()
    currency = models.CharField(max_length=3, default="RUB")
    offer_version = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]


class PaymentEvent(models.Model):
    """Каждое уведомление провайдера. event_id уникален — повтор не дублирует оплату."""

    payment = models.ForeignKey(Payment, null=True, on_delete=models.PROTECT, related_name="events")
    event_id = models.CharField(max_length=64, unique=True)
    event_type = models.CharField(max_length=40)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=255, blank=True)


class Refund(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="refunds")
    amount = models.BigIntegerField()
    reason = models.CharField(max_length=255)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created = models.DateTimeField(auto_now_add=True)


class RefundItem(models.Model):
    refund = models.ForeignKey(Refund, on_delete=models.CASCADE, related_name="items")
    order_item = models.ForeignKey(OrderItem, on_delete=models.PROTECT, related_name="refund_items")
    qty = models.PositiveIntegerField()
    amount = models.BigIntegerField()


class MockProviderPayment(models.Model):
    """Состояние на стороне тестового провайдера — для сверки статуса без доверия браузеру."""

    external_id = models.CharField(max_length=64, unique=True)
    amount = models.BigIntegerField()
    description = models.CharField(max_length=255)
    return_url = models.CharField(max_length=500)
    status = models.CharField(max_length=20, default="pending")
    created = models.DateTimeField(auto_now_add=True)
