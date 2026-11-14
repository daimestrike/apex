"""Справочник автомобилей: марка → модельный ряд → кузов → рестайлинг (FR18).

Изображение кузова принадлежит конкретной версии (кузов + рестайлинг). Записи со связями
не удаляются (on_delete=PROTECT), а архивируются.
"""
import re

from django.db import models
from django.utils.text import slugify


class Visibility(models.TextChoices):
    PUBLISHED = "published", "Показывается"
    HIDDEN = "hidden", "Скрыта"
    ARCHIVED = "archived", "Архив"


class CarNode(models.Model):
    status = models.CharField("Статус", max_length=20, choices=Visibility.choices, default=Visibility.PUBLISHED)
    sort = models.PositiveIntegerField("Порядок", default=100)

    class Meta:
        abstract = True

    @property
    def is_published(self):
        return self.status == Visibility.PUBLISHED


class Brand(CarNode):
    name = models.CharField("Марка", max_length=80, unique=True)
    slug = models.SlugField(unique=True)
    aliases = models.CharField(
        "Синонимы для поиска", max_length=255, blank=True, help_text="Через запятую: БМВ, бэха"
    )
    logo = models.ImageField("Логотип", upload_to="brands/", blank=True)

    class Meta:
        ordering = ["sort", "name"]
        verbose_name = "Марка"
        verbose_name_plural = "Марки"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name) or f"brand-{Brand.objects.count() + 1}"
        super().save(*args, **kwargs)

    def is_selectable(self):
        return self.is_published


class CarModel(CarNode):
    brand = models.ForeignKey(Brand, on_delete=models.PROTECT, related_name="models", verbose_name="Марка")
    name = models.CharField("Модельный ряд", max_length=80)
    aliases = models.CharField("Синонимы", max_length=255, blank=True)

    class Meta:
        ordering = ["brand__name", "sort", "name"]
        unique_together = [("brand", "name")]
        verbose_name = "Модельный ряд"
        verbose_name_plural = "Модельные ряды"

    def __str__(self):
        return f"{self.brand.name} {self.name}"

    def is_selectable(self):
        return self.is_published and self.brand.is_selectable()


class Body(CarNode):
    model = models.ForeignKey(CarModel, on_delete=models.PROTECT, related_name="bodies", verbose_name="Модель")
    code = models.CharField("Код кузова", max_length=40, help_text="Например G30, W213, X253")
    title = models.CharField("Название поколения", max_length=80, blank=True, help_text="Например «II поколение»")
    year_from = models.PositiveIntegerField("Год с", null=True, blank=True)
    year_to = models.PositiveIntegerField("Год по", null=True, blank=True)

    class Meta:
        ordering = ["model__brand__name", "model__name", "sort", "-year_from"]
        unique_together = [("model", "code")]
        verbose_name = "Кузов"
        verbose_name_plural = "Кузова"

    def __str__(self):
        return f"{self.model} {self.code}"

    @property
    def years(self):
        return _years(self.year_from, self.year_to)

    def is_selectable(self):
        return self.is_published and self.model.is_selectable()


class Restyling(models.TextChoices):
    PRE = "pre", "Дорестайлинг"
    REST = "rest", "Рестайлинг"
    REST2 = "rest2", "Рестайлинг 2"
    SINGLE = "single", "Без рестайлинга"


class BodyVersion(CarNode):
    """Конкретная версия кузова — к ней привязаны совместимость, гараж и изображение."""

    body = models.ForeignKey(Body, on_delete=models.PROTECT, related_name="versions", verbose_name="Кузов")
    restyling = models.CharField("Рестайлинг", max_length=10, choices=Restyling.choices, default=Restyling.PRE)
    code = models.SlugField(
        "Код версии", max_length=80, unique=True, help_text="Уникальный код для импорта, например bmw-5-g30-lci"
    )
    year_from = models.PositiveIntegerField("Год с", null=True, blank=True)
    year_to = models.PositiveIntegerField("Год по", null=True, blank=True)
    image = models.ImageField("Изображение кузова", upload_to="bodies/", blank=True)
    image_caption = models.CharField("Подпись изображения", max_length=200, blank=True)
    image_source = models.CharField("Источник изображения", max_length=200, blank=True)
    photo = models.ImageField(
        "Фото кузова", upload_to="bodies/photos/", blank=True,
        help_text="Реальное фото для гаража клиента. Без фото в гараже показывается изображение кузова",
    )
    photo_credit = models.CharField(
        "Автор и лицензия фото", max_length=300, blank=True, help_text="Например «Фото: Иван Иванов, CC BY-SA 4.0»"
    )
    photo_url = models.URLField("Страница фото", blank=True, help_text="Откуда взято фото — для указания авторства")
    photo_spots = models.JSONField(
        "Точки зон на фото", default=dict, blank=True,
        help_text='Координаты в процентах от ширины и высоты фото, например {"wheels": [72, 78]}. '
                  "Зоны без координат на фото не показываются",
    )

    class Meta:
        ordering = ["body__model__brand__name", "body__model__name", "body__code", "sort", "year_from"]
        unique_together = [("body", "restyling")]
        verbose_name = "Версия кузова"
        verbose_name_plural = "Версии кузова"

    def __str__(self):
        return self.full_name

    @property
    def brand(self):
        return self.body.model.brand

    @property
    def years(self):
        return _years(self.year_from or self.body.year_from, self.year_to or self.body.year_to)

    @property
    def short_name(self):
        return f"{self.body.code} {self.get_restyling_display().lower()}"

    @property
    def full_name(self):
        years = self.years
        return f"{self.body.model} {self.short_name}" + (f" ({years})" if years else "")

    def is_selectable(self):
        """Можно выбрать для новой машины: сама запись и вся ветка опубликованы."""
        return self.is_published and self.body.is_selectable()


def _years(year_from, year_to):
    if year_from and year_to:
        return f"{year_from}–{year_to}"
    if year_from:
        return f"с {year_from}"
    return ""


def selectable_versions():
    return BodyVersion.objects.filter(
        status=Visibility.PUBLISHED,
        body__status=Visibility.PUBLISHED,
        body__model__status=Visibility.PUBLISHED,
        body__model__brand__status=Visibility.PUBLISHED,
    )


def code_tokens(code):
    """Отдельные коды кузова: «W204/S204», «W204 / S204» → {"W204", "S204"}."""
    return {t for t in re.split(r"[\s/,;]+", (code or "").upper()) if t}


def find_body(model, code):
    """Кузов модели, у которого есть общий код с code («F10» найдёт «F10 / F11»); при нескольких — самый близкий."""
    tokens = code_tokens(code)
    best, best_overlap = None, 0
    for body in Body.objects.filter(model=model):
        overlap = len(tokens & code_tokens(body.code))
        if overlap > best_overlap:
            best, best_overlap = body, overlap
    return best
