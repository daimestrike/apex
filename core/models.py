from django.conf import settings
from django.db import models


class ShopSettings(models.Model):
    """Единственная запись с настройками магазина."""

    company_name = models.CharField("Название", max_length=100, default="APEX")
    tagline = models.CharField("Слоган", max_length=200, default="Тюнинг и обвесы под ваш кузов")
    phone = models.CharField("Телефон", max_length=40, default="+7 (861) 000-00-00")
    email = models.EmailField("Email", default="hello@apex.local")
    address = models.CharField("Адрес шоурума", max_length=255, default="Краснодар, ул. Примерная, 1")
    working_hours = models.CharField("Часы работы", max_length=120, default="Пн–Сб 10:00–20:00")
    requisites = models.TextField("Реквизиты", blank=True, default="ООО «Апекс», ИНН 0000000000, ОГРН 0000000000000")
    about_text = models.TextField(
        "О компании",
        blank=True,
        default=(
            "APEX подбирает и поставляет детали тюнинга, оптику и комплекты обвеса под конкретный кузов. "
            "Мы проверяем совместимость до оплаты и честно показываем стоимость доставки отдельно от товаров."
        ),
    )
    partners_text = models.TextField(
        "Текст для партнёров",
        blank=True,
        default=(
            "Работаем с магазинами, детейлинг-студиями и сервисами. Индивидуальные условия обсуждаем после "
            "рассмотрения заявки — оставьте контакты и расскажите о бизнесе."
        ),
    )
    auto_confirm_enabled = models.BooleanField(
        "Автоподтверждение простых заказов",
        default=False,
        help_text="Товары в наличии, совместимость подтверждена, доставка окончательная — заказ подтверждается без менеджера.",
    )
    universal_allowed = models.BooleanField(
        "Разрешить универсальные товары",
        default=False,
        help_text="Товары без привязки к кузову показываются только с явной маркировкой «Универсальный».",
    )
    offer_valid_hours =models.PositiveIntegerField("Срок действия предложения, ч", default=24)
    reserve_hours = models.PositiveIntegerField("Срок резерва, ч", default=24)
    response_promise = models.CharField(
        "Обещание по ответу", max_length=200, default="Менеджер свяжется с вами в течение 15 минут в рабочее время."
    )

    class Meta:
        verbose_name = "Настройки магазина"

    def __str__(self):
        return "Настройки магазина"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class City(models.Model):
    name = models.CharField("Город", max_length=100, unique=True)
    region = models.CharField("Регион", max_length=120, blank=True)
    is_active = models.BooleanField("Показывать", default=True)
    sort = models.PositiveIntegerField("Порядок", default=100)

    class Meta:
        ordering = ["sort", "name"]
        verbose_name = "Город"
        verbose_name_plural = "Города"

    def __str__(self):
        return self.name


class DeliveryMethod(models.TextChoices):
    PICKUP = "pickup", "Самовывоз"
    TERMINAL = "terminal", "Транспортная компания до терминала"
    COURIER = "courier", "Доставка по адресу"


class DeliveryPayer(models.TextChoices):
    SHOP = "shop", "Оплачивается магазину вместе с заказом"
    CARRIER = "carrier", "Оплачивается перевозчику при получении"


class DeliveryTariff(models.Model):
    """Базовый тариф по городу. Окончательную сумму заказа фиксирует менеджер (FR08)."""

    city = models.ForeignKey(City, on_delete=models.CASCADE, related_name="tariffs", verbose_name="Город")
    method = models.CharField("Способ", max_length=20, choices=DeliveryMethod.choices)
    carrier = models.CharField("Перевозчик", max_length=100, blank=True)
    base_cost = models.BigIntegerField(
        "Базовая стоимость, коп.", null=True, blank=True, help_text="Пусто — рассчитает менеджер"
    )
    is_final = models.BooleanField(
        "Окончательный тариф", default=False, help_text="Гарантирует ли тариф доставку груза в пределах ограничений"
    )
    payer = models.CharField("Кому платит клиент", max_length=20, choices=DeliveryPayer.choices, default=DeliveryPayer.SHOP)
    max_weight_kg = models.DecimalField("Макс. вес места, кг", max_digits=7, decimal_places=2, null=True, blank=True)
    max_length_cm = models.PositiveIntegerField("Макс. длина места, см", null=True, blank=True)
    note = models.CharField("Примечание", max_length=255, blank=True)
    is_active = models.BooleanField("Активен", default=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["city__sort", "city__name", "method"]
        unique_together = [("city", "method")]
        verbose_name = "Тариф доставки"
        verbose_name_plural = "Тарифы доставки"

    def __str__(self):
        return f"{self.city} — {self.get_method_display()}"


class AuditLog(models.Model):
    """Журнал критичных действий: кто, когда и что изменил."""

    created = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    object_type = models.CharField(max_length=50, db_index=True)
    object_id = models.CharField(max_length=50, db_index=True)
    action = models.CharField(max_length=60)
    message = models.TextField(blank=True)
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created", "-id"]

    def __str__(self):
        return f"{self.created:%d.%m.%Y %H:%M} {self.object_type}#{self.object_id} {self.action}"


class Outbox(models.Model):
    """Очередь исходящих сообщений с повторами: сбой отправки не теряет обращение."""

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает"
        SENT = "sent", "Отправлено"
        FAILED = "failed", "Ошибка"

    created = models.DateTimeField(auto_now_add=True)
    channel = models.CharField(max_length=20, default="email")
    to = models.CharField(max_length=255)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField("Следующая попытка", null=True, blank=True, db_index=True)
    related = models.CharField(max_length=60, blank=True)

    class Meta:
        ordering = ["-created"]


class AnalyticsEvent(models.Model):
    """Серверные события воронки. Без телефона, VIN, адреса и фото (FR13)."""

    created = models.DateTimeField(auto_now_add=True, db_index=True)
    name = models.CharField(max_length=40, db_index=True)
    visitor = models.CharField(max_length=40, blank=True, db_index=True)
    sku = models.CharField(max_length=64, blank=True)
    order_id = models.CharField(max_length=32, blank=True)
    lead_id = models.CharField(max_length=32, blank=True)
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created"]
