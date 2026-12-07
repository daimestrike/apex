from django.conf import settings
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from cars.models import BodyVersion
from core.models import ShopSettings


class Section(models.TextChoices):
    PARTS = "parts", "Запчасти"
    BODYKIT = "bodykit", "Боди кит"


class SaleMode(models.TextChoices):
    """Ровно два режима продажи (FR19). Публикация хранится отдельно."""

    IN_STOCK = "in_stock", "В наличии"
    ON_ORDER = "on_order", "Под заказ"


class Publication(models.TextChoices):
    DRAFT = "draft", "Черновик"
    PUBLISHED = "published", "Опубликован"
    HIDDEN = "hidden", "Скрыт"
    ARCHIVED = "archived", "Архив"


class Unit(models.TextChoices):
    PIECE = "piece", "штука"
    PAIR = "pair", "пара"
    KIT = "kit", "комплект"


class Slot(models.TextChoices):
    """Зона машины в гараже: точка на изображении кузова и группа прокачки."""

    KIT = "kit", "Обвес целиком"
    BUMPERS = "bumpers", "Бамперы"
    HOOD = "hood", "Капот и крылья"
    GRILLE = "grille", "Решётка"
    AERO = "aero", "Аэродинамика"
    LIGHTS = "lights", "Оптика"
    WHEELS = "wheels", "Колёса"
    EXHAUST = "exhaust", "Выхлоп"
    INTERIOR = "interior", "Салон"


class Category(models.Model):
    section = models.CharField("Раздел", max_length=20, choices=Section.choices, default=Section.PARTS)
    slot = models.CharField("Зона машины в гараже", max_length=20, choices=Slot.choices, blank=True,
                            help_text="Где точка этой категории на машине в гараже клиента")
    name = models.CharField("Название", max_length=100)
    slug = models.SlugField(unique=True)
    description = models.TextField("Описание", blank=True)
    seo_title = models.CharField("SEO title", max_length=160, blank=True)
    seo_description = models.CharField("SEO description", max_length=300, blank=True)
    is_active = models.BooleanField("Активна", default=True)
    sort = models.PositiveIntegerField("Порядок", default=100)

    class Meta:
        ordering = ["section", "sort", "name"]
        verbose_name = "Категория"
        verbose_name_plural = "Категории"

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        name = "bodykit_category" if self.section == Section.BODYKIT else "parts_category"
        return reverse(name, args=[self.slug])


class Manufacturer(models.Model):
    """Производитель товара — отдельно от марки автомобиля (FR01)."""

    name = models.CharField("Название", max_length=100, unique=True)
    country = models.CharField("Страна", max_length=60, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Производитель"
        verbose_name_plural = "Производители"

    def __str__(self):
        return self.name


class ProductQuerySet(models.QuerySet):
    def published(self):
        return self.filter(publication=Publication.PUBLISHED, category__is_active=True)


class Product(models.Model):
    section = models.CharField("Раздел", max_length=20, choices=Section.choices, default=Section.PARTS)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="products", verbose_name="Категория")
    manufacturer = models.ForeignKey(
        Manufacturer, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="Производитель"
    )
    name = models.CharField("Короткое название", max_length=160)
    slug = models.SlugField("URL", max_length=180, unique=True)
    sku = models.CharField("SKU", max_length=64, unique=True)
    supplier_article = models.CharField("Артикул поставщика", max_length=64, blank=True)
    synonyms = models.CharField("Поисковые синонимы", max_length=300, blank=True)
    description = models.TextField("Описание", blank=True)
    kit_contents = models.TextField("Состав поставки", blank=True, help_text="По одной позиции в строке")
    material = models.CharField("Материал", max_length=100, blank=True)
    finish = models.CharField("Отделка / цвет", max_length=100, blank=True)

    needs_painting = models.BooleanField("Требуется окраска", default=False)
    needs_fasteners = models.BooleanField("Нужен отдельный крепёж", default=False)
    needs_adapters = models.BooleanField("Нужны переходники", default=False)
    needs_coding = models.BooleanField("Требуется кодирование", default=False)
    needs_other_parts = models.BooleanField("Требуется замена соседних деталей", default=False)
    requirements_note = models.CharField(
        "Обязательные доработки", max_length=300, blank=True, help_text="Например: требуется бампер в стиле M"
    )

    unit = models.CharField("Единица продажи", max_length=10, choices=Unit.choices, default=Unit.PIECE)
    sale_mode = models.CharField("Режим продажи", max_length=20, choices=SaleMode.choices, default=SaleMode.IN_STOCK)
    publication = models.CharField("Публикация", max_length=20, choices=Publication.choices, default=Publication.DRAFT)
    is_universal = models.BooleanField(
        "Универсальный товар", default=False, help_text="Разрешается только отдельной настройкой владельца"
    )
    is_featured = models.BooleanField("Популярный (на главной)", default=False)

    price = models.BigIntegerField("Цена, коп.", null=True, blank=True, help_text="Пусто — цена по запросу")
    old_price = models.BigIntegerField("Старая цена, коп.", null=True, blank=True)
    stock = models.PositiveIntegerField("Остаток", default=0)
    reserved = models.PositiveIntegerField("В резерве", default=0)
    lead_time = models.CharField("Ориентир срока под заказ", max_length=100, blank=True)
    on_order_note = models.CharField(
        "Порядок подтверждения", max_length=255, blank=True,
        default="Срок и стоимость подтверждает менеджер до оплаты.",
    )

    weight_g = models.PositiveIntegerField("Вес детали, г", null=True, blank=True)
    pack_places = models.PositiveIntegerField("Мест в упаковке", default=1)
    pack_weight_g = models.PositiveIntegerField("Вес места брутто, г", null=True, blank=True)
    pack_length_cm = models.PositiveIntegerField("Длина места, см", null=True, blank=True)
    pack_width_cm = models.PositiveIntegerField("Ширина места, см", null=True, blank=True)
    pack_height_cm = models.PositiveIntegerField("Высота места, см", null=True, blank=True)

    seo_title = models.CharField("SEO title", max_length=160, blank=True)
    seo_description = models.CharField("SEO description", max_length=300, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        ordering = ["-published_at", "-id"]
        verbose_name = "Товар"
        verbose_name_plural = "Товары"

    def __str__(self):
        return f"{self.name} ({self.sku})"

    def get_absolute_url(self):
        return reverse("product", args=[self.slug])

    # --- наличие и цена -------------------------------------------------
    @property
    def available_qty(self):
        return max(self.stock - self.reserved, 0)

    @property
    def has_price(self):
        return self.price is not None and self.price > 0

    @property
    def is_on_order(self):
        return self.sale_mode == SaleMode.ON_ORDER

    def active_sale(self, now=None):
        # Кэш живёт в пределах одного запроса и только для «текущего» времени: явно переданный now
        # (тесты, расчёт исторической цены) не должен получать устаревшую акцию из кэша.
        explicit = now is not None
        now = now or timezone.now()
        if not explicit:
            cache = getattr(self, "_sale_cache", None)
            if cache is not None and cache[0] == now.date():
                return cache[1]
        entry = (
            self.sale_entries.filter(is_published=True, starts_at__lte=now)
            .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
            .order_by("sale_price")
            .first()
        )
        if not explicit:
            self._sale_cache = (now.date(), entry)
        return entry

    def current_price(self, now=None):
        """Цена с учётом распродажи. None — цена по запросу."""
        if not self.has_price:
            return None
        sale = self.active_sale(now)
        if sale and 0 < sale.sale_price < self.price:
            return sale.sale_price
        return self.price

    def display_old_price(self, now=None):
        """Старая цена видна, только если она больше текущей (п. 4 улучшений)."""
        current = self.current_price(now)
        if current is None:
            return None
        candidates = [p for p in (self.old_price, self.price) if p and p > current]
        return max(candidates) if candidates else None

    @property
    def cover(self):
        images = list(self.images.all())
        for img in images:
            if img.is_cover:
                return img
        return images[0] if images else None

    @property
    def requirement_list(self):
        items = []
        if self.needs_painting:
            items.append("требуется окраска")
        if self.needs_fasteners:
            items.append("нужен отдельный крепёж")
        if self.needs_adapters:
            items.append("нужны переходники")
        if self.needs_coding:
            items.append("требуется кодирование")
        if self.needs_other_parts:
            items.append("требуется замена соседних деталей")
        if self.requirements_note:
            items.append(self.requirements_note)
        return items

    @property
    def kit_lines(self):
        return [line.strip() for line in self.kit_contents.splitlines() if line.strip()]

    def publish_errors(self):
        """Причины, по которым товар нельзя опубликовать (FR10, FR18, FR19, FR20)."""
        errors = []
        if not self.name.strip():
            errors.append("Не заполнено название")
        if not self.sku.strip():
            errors.append("Не заполнен SKU")
        if self.section == Section.BODYKIT and self.sale_mode != SaleMode.ON_ORDER:
            errors.append("Боди кит продаётся только под заказ")
        if self.sale_mode == SaleMode.IN_STOCK and self.available_qty <= 0:
            errors.append("Нулевой остаток: переведите товар в «Под заказ» или скройте")
        if self.sale_mode == SaleMode.ON_ORDER and not self.lead_time:
            errors.append("Для товара под заказ укажите ориентир срока")
        if self.is_universal:
            if not ShopSettings.get().universal_allowed:
                errors.append("Универсальные товары не разрешены владельцем")
        elif not self.pk or not self.compatibility.filter(status__in=Compatibility.LISTED).exists():
            errors.append("Нужна хотя бы одна привязка к кузову и рестайлингу")
        if self.old_price and self.price and self.old_price <= self.price:
            errors.append("Старая цена должна быть больше текущей")
        return errors


class ProductImage(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField("Файл", upload_to="products/%Y/%m/")
    alt = models.CharField("Альтернативный текст", max_length=200, blank=True)
    caption = models.CharField("Подпись", max_length=200, blank=True)
    position = models.PositiveIntegerField("Порядок", default=0)
    is_cover = models.BooleanField("Обложка", default=False)

    class Meta:
        ordering = ["-is_cover", "position", "id"]

    def __str__(self):
        return self.alt or self.image.name


class CompatStatus(models.TextChoices):
    CONFIRMED = "confirmed", "Подтверждена по каталогу"
    NEEDS_CHECK = "needs_check", "Требует проверки"
    NOT_FIT = "not_fit", "Не подходит"


class Compatibility(models.Model):
    """Связь SKU с версией кузова. Отсутствие связи ≠ совместимость (FR04)."""

    LISTED = [CompatStatus.CONFIRMED, CompatStatus.NEEDS_CHECK]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="compatibility")
    version = models.ForeignKey(
        BodyVersion, on_delete=models.PROTECT, related_name="compatibility", verbose_name="Версия кузова"
    )
    status = models.CharField("Статус", max_length=20, choices=CompatStatus.choices, default=CompatStatus.CONFIRMED)
    restrictions = models.CharField("Ограничения комплектации", max_length=300, blank=True)
    required_mods = models.CharField("Обязательные доработки", max_length=300, blank=True)
    source = models.CharField("Источник данных", max_length=200, blank=True)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [("product", "version")]
        verbose_name = "Совместимость"
        verbose_name_plural = "Совместимость"

    def __str__(self):
        return f"{self.product.sku} → {self.version}: {self.get_status_display()}"


class ProductDependency(models.Model):
    class Kind(models.TextChoices):
        REQUIRED = "required", "Обязательно"
        RECOMMENDED = "recommended", "Рекомендуется"

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="dependencies")
    depends_on = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="required_by", verbose_name="Товар")
    kind = models.CharField("Тип", max_length=20, choices=Kind.choices, default=Kind.RECOMMENDED)
    reason = models.CharField("Причина", max_length=200, blank=True)
    qty = models.PositiveIntegerField("Количество", default=1)

    class Meta:
        unique_together = [("product", "depends_on")]


class SaleEntry(models.Model):
    """Ручная подборка распродажи: тот же товар, без копий и отдельных остатков (FR20)."""

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="sale_entries", verbose_name="Товар")
    sale_price = models.BigIntegerField("Акционная цена, коп.")
    starts_at = models.DateTimeField("Начало", default=timezone.now)
    ends_at = models.DateTimeField("Окончание", null=True, blank=True)
    is_published = models.BooleanField("Опубликована", default=True)
    position = models.PositiveIntegerField("Порядок показа", default=100)
    notified = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ["position", "-starts_at"]
        verbose_name = "Позиция распродажи"
        verbose_name_plural = "Распродажа"

    def __str__(self):
        return f"Распродажа: {self.product.name}"

    def is_active(self, now=None):
        now = now or timezone.now()
        return self.is_published and self.starts_at <= now and (self.ends_at is None or self.ends_at > now)


class SearchSynonym(models.Model):
    term = models.CharField("Запрос", max_length=60, unique=True, help_text="Как пишет покупатель: бмв")
    replacement = models.CharField("Искать как", max_length=60, help_text="Как в каталоге: bmw")

    class Meta:
        ordering = ["term"]
        verbose_name = "Синоним поиска"
        verbose_name_plural = "Синонимы поиска"

    def __str__(self):
        return f"{self.term} → {self.replacement}"
