from django.conf import settings
from django.db import models

from cars.models import BodyVersion
from core.models import City


class Customer(models.Model):
    """Карточка клиента в CRM. Зарегистрированный покупатель связан с User."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="customer"
    )
    name = models.CharField("Имя", max_length=120)
    phone = models.CharField("Телефон", max_length=20, blank=True, db_index=True)
    email = models.EmailField("Email", blank=True, db_index=True)
    email_confirmed = models.BooleanField("Email подтверждён", default=False)
    city = models.ForeignKey(City, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Город")
    is_partner = models.BooleanField("Партнёр", default=False)
    notify_new = models.BooleanField("Новые совместимые товары", default=True)
    notify_stock = models.BooleanField("Поступление в наличие", default=True)
    notify_sale = models.BooleanField("Попадание в распродажу", default=True)
    avatar = models.ImageField("Аватар", upload_to="avatars/", blank=True)
    merged_into = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="merged")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        verbose_name = "Клиент"
        verbose_name_plural = "Клиенты"

    def __str__(self):
        return self.name or self.phone or f"Клиент #{self.pk}"

    @property
    def primary_car(self):
        return self.cars.order_by("-is_primary", "id").first()

    @property
    def default_address(self):
        return self.addresses.order_by("-is_default", "id").first()


class Address(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="addresses")
    city = models.ForeignKey(City, on_delete=models.PROTECT, verbose_name="Город")
    address = models.CharField("Адрес", max_length=255)
    recipient = models.CharField("Получатель", max_length=120, blank=True)
    phone = models.CharField("Телефон получателя", max_length=20, blank=True)
    is_default = models.BooleanField("Основной адрес", default=False)

    class Meta:
        ordering = ["-is_default", "id"]

    def __str__(self):
        return f"{self.city}, {self.address}"


class GarageCar(models.Model):
    """Машина в гараже. Количество машин не ограничено (FR15)."""

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="cars")
    version = models.ForeignKey(BodyVersion, on_delete=models.PROTECT, related_name="garage_cars", verbose_name="Кузов")
    year = models.PositiveIntegerField("Год выпуска", null=True, blank=True)
    name = models.CharField("Имя машины", max_length=60, blank=True, help_text="Например «Рабочая» или «Проект»")
    vin = models.CharField("VIN", max_length=17, blank=True)
    photo = models.ImageField("Своё фото", upload_to="garage/", blank=True)
    is_primary = models.BooleanField("Основная", default=False)
    notify = models.BooleanField("Уведомления по этой машине", default=True)
    # Ссылка «Моя машина» (QR на карточке в приложении): открывает публичную страницу без данных владельца.
    share_token = models.CharField("Токен публичной ссылки", max_length=32, null=True, blank=True,
                                   unique=True, editable=False)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_primary", "id"]

    def ensure_share_token(self) -> str:
        """Выдаёт токен публичной ссылки, создавая его при первом обращении."""
        if not self.share_token:
            import secrets
            self.share_token = secrets.token_urlsafe(12)
            type(self).objects.filter(pk=self.pk).update(share_token=self.share_token)
        return self.share_token

    def __str__(self):
        return self.title

    @property
    def title(self):
        base = f"{self.version.body.model} {self.version.body.code}"
        return f"{self.name} · {base}" if self.name else base


class ProjectItem(models.Model):
    """Деталь в проекте машины: клиент собирает тюнинг под конкретную машину и отправляет в корзину целиком."""

    car = models.ForeignKey(GarageCar, on_delete=models.CASCADE, related_name="project")
    product = models.ForeignKey("catalog.Product", on_delete=models.CASCADE, related_name="+")
    qty = models.PositiveIntegerField(default=1)
    added = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added", "id"]
        constraints = [models.UniqueConstraint(fields=["car", "product"], name="uniq_project_item")]


class CarLogEntry(models.Model):
    """Запись в истории машины, которую ведёт владелец: установка, сервис, пробег. Заказы попадают в историю сами."""

    car = models.ForeignKey(GarageCar, on_delete=models.CASCADE, related_name="log")
    date = models.DateField("Дата")
    title = models.CharField("Что сделано", max_length=120)
    mileage = models.PositiveIntegerField("Пробег, км", null=True, blank=True)
    note = models.CharField("Подробности", max_length=500, blank=True, help_text="Где ставили, что заметили")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return self.title


class Notification(models.Model):
    class Kind(models.TextChoices):
        NEW = "new", "Новый совместимый товар"
        STOCK = "stock", "Поступление в наличие"
        SALE = "sale", "Распродажа"
        ORDER = "order", "Заказ"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="notifications")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    event_key = models.CharField(max_length=80)
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    cars = models.CharField("Машины", max_length=500, blank=True)
    product = models.ForeignKey("catalog.Product", null=True, blank=True, on_delete=models.CASCADE)
    order = models.ForeignKey("orders.Order", null=True, blank=True, on_delete=models.CASCADE)
    channel = models.CharField(max_length=20, default="site")
    created = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created"]
        constraints = [models.UniqueConstraint(fields=["customer", "event_key"], name="uniq_notification_event")]

    def __str__(self):
        return self.title


class DiscountRule(models.Model):
    """Правило накопительной скидки (FR17). Пока не активировано — сайт ничего не обещает."""

    class Combine(models.TextChoices):
        EXCLUDE_SALE = "exclude_sale", "Не применять к товарам распродажи"
        BEST = "best", "Лучший из вариантов для клиента"
        STACK = "stack", "Применять поверх акционной цены"

    is_active = models.BooleanField("Программа включена", default=False)
    threshold = models.BigIntegerField("Порог накоплений, коп.", default=100_000_000)
    percent = models.DecimalField("Скидка, %", max_digits=5, decimal_places=2, null=True, blank=True)
    combine_mode = models.CharField(
        "Сочетание с распродажей", max_length=20, choices=Combine.choices, default=Combine.EXCLUDE_SALE
    )
    excluded_categories = models.ManyToManyField(
        "catalog.Category", blank=True, verbose_name="Категории без скидки"
    )
    version = models.PositiveIntegerField(default=1, editable=False)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Правило накопительной скидки"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def is_effective(self):
        return self.is_active and self.percent is not None and self.percent > 0


class LoyaltyEntry(models.Model):
    """Движение накоплений: начисление за исполненные позиции, сторно за возвраты, ручные корректировки."""

    class Kind(models.TextChoices):
        ACCRUAL = "accrual", "Начисление"
        REVERSAL = "reversal", "Сторно (возврат)"
        MANUAL = "manual", "Ручная корректировка"

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="loyalty_entries")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.BigIntegerField("Сумма, коп.")
    order = models.ForeignKey("orders.Order", null=True, blank=True, on_delete=models.PROTECT)
    order_item = models.ForeignKey("orders.OrderItem", null=True, blank=True, on_delete=models.PROTECT)
    refund_item = models.ForeignKey("orders.RefundItem", null=True, blank=True, on_delete=models.PROTECT)
    reason = models.CharField("Причина", max_length=255, blank=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(
                fields=["order_item"], condition=models.Q(kind="accrual"), name="uniq_accrual_per_item"
            ),
            models.UniqueConstraint(
                fields=["refund_item"], condition=models.Q(kind="reversal"), name="uniq_reversal_per_refund_item"
            ),
        ]
