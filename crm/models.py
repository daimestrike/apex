from django.conf import settings
from django.db import models

from cars.models import BodyVersion
from catalog.models import Product
from core.models import City
from customers.models import Customer, GarageCar


class Lead(models.Model):
    """Обращение: подбор, установка, консультация. Воронка отделена от статусов заказа."""

    class Kind(models.TextChoices):
        SELECTION = "selection", "Подбор"
        INSTALL = "install", "Установка"
        PRICE = "price", "Запрос цены"
        COMPAT = "compat", "Проверка совместимости"

    class Status(models.TextChoices):
        NEW = "new", "Новое"
        IN_PROGRESS = "in_progress", "Подбор и уточнение"
        OFFER = "offer", "Предложение"
        AGREEMENT = "agreement", "Согласование"
        WON = "won", "Заказ создан"
        CLOSED = "closed", "Закрыто"

    kind = models.CharField("Тип", max_length=20, choices=Kind.choices, default=Kind.SELECTION)
    status = models.CharField("Этап", max_length=20, choices=Status.choices, default=Status.NEW)
    close_reason = models.CharField("Причина закрытия", max_length=255, blank=True)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.PROTECT, related_name="leads")
    name = models.CharField("Имя", max_length=120)
    phone = models.CharField("Телефон", max_length=20)
    email = models.EmailField("Email", blank=True)
    city = models.ForeignKey(City, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Город")
    version = models.ForeignKey(
        BodyVersion, null=True, blank=True, on_delete=models.PROTECT, verbose_name="Автомобиль из справочника"
    )
    car_text = models.CharField("Автомобиль (как указал клиент)", max_length=200, blank=True)
    garage_car = models.ForeignKey(
        GarageCar, null=True, blank=True, on_delete=models.SET_NULL, related_name="leads",
        verbose_name="Машина из гаража", help_text="Обращение по проекту тюнинга этой машины",
    )
    task = models.TextField("Задача")
    desired_date = models.CharField("Пожелания по дате", max_length=100, blank=True)
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Товар")
    sku = models.CharField(max_length=64, blank=True)
    source_url = models.CharField(max_length=500, blank=True)
    utm_source = models.CharField(max_length=100, blank=True)
    utm_campaign = models.CharField(max_length=100, blank=True)
    landing_url = models.CharField(max_length=500, blank=True)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Ответственный"
    )
    next_action_at = models.DateTimeField("Следующее действие", null=True, blank=True)
    next_action_note = models.CharField("Что сделать", max_length=255, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created"]

    def __str__(self):
        return f"Обращение #{self.pk} — {self.get_kind_display()}"

    @property
    def is_closed(self):
        return self.status in (self.Status.WON, self.Status.CLOSED)

    @property
    def car_display(self):
        return self.version.full_name if self.version else self.car_text


class LeadPhoto(models.Model):
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="photos")
    image = models.ImageField(upload_to="leads/%Y/%m/")


class PartnerApplication(models.Model):
    class BusinessType(models.TextChoices):
        SHOP = "shop", "Магазин"
        SERVICE = "service", "Автосервис"
        STUDIO = "studio", "Тюнинг или детейлинг-студия"
        OTHER = "other", "Другое"

    class Status(models.TextChoices):
        NEW = "new", "Новая"
        IN_REVIEW = "in_review", "На рассмотрении"
        ACCEPTED = "accepted", "Принята"
        REJECTED = "rejected", "Отклонена"

    name = models.CharField("Контактное лицо", max_length=120)
    phone = models.CharField("Телефон", max_length=20)
    email = models.EmailField("Email", blank=True)
    city = models.CharField("Город", max_length=100)
    company = models.CharField("Название компании", max_length=160)
    business_type = models.CharField("Тип бизнеса", max_length=20, choices=BusinessType.choices)
    comment = models.TextField("Комментарий", blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW)
    internal_reason = models.CharField("Внутренняя причина решения", max_length=255, blank=True)
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]


class StaffComment(models.Model):
    """Внутренний комментарий сотрудника. Покупателю не показывается."""

    object_type = models.CharField(max_length=30, db_index=True)
    object_id = models.CharField(max_length=30, db_index=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    text = models.TextField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]


class TelegramChat(models.Model):
    """Чат Telegram, куда бот присылает уведомления о новых заказах и обращениях. Подключает сотрудник из CRM."""

    chat_id = models.BigIntegerField(unique=True)
    title = models.CharField("Чат", max_length=120, blank=True)
    kind = models.CharField("Тип", max_length=20, default="private")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="telegram_chats", verbose_name="Подключил")
    is_active = models.BooleanField("Включено", default=True)
    # Чат, добавленный по ID, ждёт, пока человек нажмёт «Старт» в боте: до этого бот не может ему писать.
    confirmed = models.BooleanField("Бот запущен в чате", default=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_active", "-created"]

    def __str__(self):
        return self.title or str(self.chat_id)
