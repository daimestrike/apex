import re
from dataclasses import dataclass, field
from typing import List

from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    Category, Compatibility, CompatStatus, Product, ProductImage, Publication, SaleEntry, SaleMode, SearchSynonym, Section,
)
from core.models import ShopSettings


def storefront_products():
    return (
        Product.objects.published()
        .select_related("category", "manufacturer")
        .prefetch_related(Prefetch("images", queryset=ProductImage.objects.order_by("-is_cover", "position", "id")))
    )


def active_sale_q(now=None):
    now = now or timezone.now()
    entries = SaleEntry.objects.filter(product=OuterRef("pk"), is_published=True, starts_at__lte=now).filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=now)
    )
    return Exists(entries)


def filter_by_car(qs, selection):
    """Только SKU с подходящей связью. Универсальные — при разрешении владельца (FR01)."""
    version_ids = selection.version_ids()
    linked = Compatibility.objects.filter(
        product=OuterRef("pk"), version_id__in=version_ids, status__in=Compatibility.LISTED
    )
    condition = Q(Exists(linked))
    if ShopSettings.get().universal_allowed:
        condition |= Q(is_universal=True)
    return qs.filter(condition)


def compat_for(product, selection):
    """Результат проверки для конкретной машины: confirmed / needs_check / not_fit / unknown / universal."""
    if selection is None:
        return None
    links = {c.version_id: c for c in product.compatibility.all()}
    ids = selection.version_ids()
    found = [links[i] for i in ids if i in links]
    if any(c.status == CompatStatus.CONFIRMED for c in found):
        status = "confirmed" if selection.is_exact else "needs_check"
    elif any(c.status == CompatStatus.NEEDS_CHECK for c in found):
        status = "needs_check"
    elif found:
        status = "not_fit"
    elif product.is_universal and ShopSettings.get().universal_allowed:
        status = "universal"
    else:
        status = "unknown"
    link = found[0] if found else None
    return {"status": status, "link": link}


@dataclass
class CarShowcase:
    """Что магазин может предложить конкретной машине: счётчики, категории и свежие позиции."""

    total: int = 0
    parts: int = 0
    bodykit: int = 0
    in_stock: int = 0
    sale: int = 0
    links: dict = field(default_factory=dict)
    categories: List[tuple] = field(default_factory=list)  # (категория, количество, ссылка с машиной)
    picks: List[Product] = field(default_factory=list)


def car_showcase(selection, limit=8):
    base = filter_by_car(storefront_products(), selection)
    counts = base.order_by().aggregate(
        total=Count("pk"),
        parts=Count("pk", filter=Q(section=Section.PARTS)),
        bodykit=Count("pk", filter=Q(section=Section.BODYKIT)),
        in_stock=Count("pk", filter=Q(sale_mode=SaleMode.IN_STOCK)),
    )
    qs = selection.querystring()
    show = CarShowcase(**counts, sale=base.filter(active_sale_q()).count())
    show.links = {
        "parts": f"{reverse('parts')}?{qs}", "bodykit": f"{reverse('bodykit')}?{qs}", "sale": f"{reverse('sale')}?{qs}",
        "in_stock": f"{reverse('parts')}?{qs}&mode={SaleMode.IN_STOCK}",
    }
    per_category = dict(base.order_by().values_list("category_id").annotate(n=Count("pk")))
    for category in Category.objects.filter(pk__in=per_category, is_active=True).order_by("section", "sort", "name"):
        show.categories.append((category, per_category[category.pk], f"{category.get_absolute_url()}?{qs}"))
    show.picks = list(base.prefetch_related("compatibility")[:limit])
    for product in show.picks:
        product.compat = compat_for(product, selection)
    return show


COMPAT_LABELS = {
    "confirmed": "Подходит — подтверждено по каталогу",
    "needs_check": "Требует проверки менеджером",
    "not_fit": "Не подходит",
    "unknown": "Нет подтверждённых данных о совместимости",
    "universal": "Универсальный товар",
}


def normalize_query(q):
    q = (q or "").strip().lower()
    if not q:
        return ""
    words = []
    synonyms = {s.term.lower(): s.replacement.lower() for s in SearchSynonym.objects.all()}
    for word in re.split(r"\s+", q):
        words.append(synonyms.get(word, word))
    return " ".join(words)


def search(qs, q):
    """Название, SKU, артикул поставщика, синонимы, код кузова, марка (рус/лат)."""
    q = normalize_query(q)
    if not q:
        return qs
    for word in q.split():
        cond = (
            Q(name__icontains=word) | Q(sku__iexact=word) | Q(sku__icontains=word)
            | Q(supplier_article__icontains=word) | Q(synonyms__icontains=word)
            | Q(compatibility__version__body__code__iexact=word)
            # кузов из нескольких кодов: «W177 / V177» находится и по W177, и по V177
            | Q(compatibility__version__body__code__iregex=rf"(^|[\s/]){re.escape(word)}($|[\s/])")
            | Q(compatibility__version__body__model__aliases__icontains=word)
            | Q(compatibility__version__body__model__name__icontains=word)
            | Q(compatibility__version__body__model__brand__name__icontains=word)
            | Q(compatibility__version__body__model__brand__aliases__icontains=word)
            | Q(category__name__icontains=word)
        )
        # SQLite не умеет регистронезависимо сравнивать кириллицу — дублируем вариант с заглавной.
        cap = word[:1].upper() + word[1:]
        if cap != word:
            cond |= Q(name__contains=cap) | Q(category__name__contains=cap) | Q(synonyms__contains=cap)
        qs = qs.filter(cond)
    return qs.distinct()


# --- события для уведомлений -------------------------------------------------

def snapshot(product):
    return {
        "publication": product.publication,
        "available": product.available_qty if product.pk else 0,
        "sale_mode": product.sale_mode,
    }


def emit_product_events(product, before):
    """Сравнивает состояние до и после сохранения. Изменение только текста не рассылает ничего."""
    from customers.services import notify_garage

    after = snapshot(product)
    if after["publication"] != Publication.PUBLISHED:
        return
    if before is None or before["publication"] != Publication.PUBLISHED:
        notify_garage(product, "new", f"new:{product.pk}")
        return
    became_available = after["sale_mode"] == SaleMode.IN_STOCK and after["available"] > 0 and (
        before["available"] <= 0 or before["sale_mode"] != SaleMode.IN_STOCK
    )
    if became_available:
        notify_garage(product, "stock", f"stock:{product.pk}:{timezone.localdate():%Y%m%d}")


def emit_sale_event(entry):
    from customers.services import notify_garage

    if entry.is_active() and not entry.notified:
        sent = notify_garage(entry.product, "sale", f"sale:{entry.pk}")
        SaleEntry.objects.filter(pk=entry.pk).update(notified=True)
        return sent
    return 0


def popular_models(per_brand=8, brands=5):
    """«Популярные модели» на главной: по одной карточке на кузов с фото, до per_brand на марку; сначала кузова,
    под которые больше деталей. Плюс марки для фильтра — самые представленные."""
    from cars.models import selectable_versions

    parts = {}
    links = (Compatibility.objects.filter(status__in=Compatibility.LISTED, product__in=Product.objects.published())
             .filter(version__in=selectable_versions()))
    for version_id, product_id in links.values_list("version_id", "product_id"):
        parts.setdefault(version_id, set()).add(product_id)
    versions = list(selectable_versions().exclude(photo="").select_related("body__model__brand"))
    # Демо-рендеры (seed_apex) не смешиваем с настоящими фото, если настоящих хватает на ряд.
    real = [v for v in versions if "demo-" not in v.photo.name]
    versions = real if len(real) >= 4 else versions
    versions.sort(key=lambda v: (-len(parts.get(v.pk, ())), v.body.model.brand.sort, v.body.model.brand.name,
                                 v.body.model.name, v.body.code, v.restyling != "rest"))
    by_brand = {}
    seen = set()
    for v in versions:
        if v.body_id in seen:
            continue
        seen.add(v.body_id)
        v.parts = len(parts.get(v.pk, ()))
        v.studio = not v.photo_credit
        cards = by_brand.setdefault(v.body.model.brand, [])
        if len(cards) < per_brand:
            cards.append(v)
    top = sorted(by_brand, key=lambda b: (-len(by_brand[b]), b.sort, b.name))[:brands]
    # Порядок для «Все бренды»: сначала кузова с деталями, дальше марки по очереди — чтобы первая строка не была одной маркой.
    queues = [list(by_brand[b]) for b in top]
    picked = sorted((v for q in queues for v in q if v.parts), key=lambda v: -v.parts)
    queues = [[v for v in q if not v.parts] for q in queues]
    while any(queues):
        for q in queues:
            if q:
                picked.append(q.pop(0))
    return {"cards": picked, "brands": sorted(top, key=lambda b: (b.sort, b.name))}


def landing_showcase(bodies=8):
    """Для главной без выбранной машины: кузова с реальным фото и марки — с числом деталей в продаже."""
    from cars.models import Brand, selectable_versions

    links = (Compatibility.objects.filter(status__in=Compatibility.LISTED, product__in=Product.objects.published())
             .filter(version__in=selectable_versions()))
    per_version, per_brand = {}, {}
    for version_id, brand_id, product_id in links.values_list("version_id", "version__body__model__brand_id",
                                                              "product_id"):
        per_version.setdefault(version_id, set()).add(product_id)
        per_brand.setdefault(brand_id, set()).add(product_id)
    versions = list(selectable_versions().exclude(photo="").filter(pk__in=per_version)
                    .select_related("body__model__brand"))
    versions.sort(key=lambda v: (-len(per_version[v.pk]), v.pk))
    picked, seen = [], set()
    for v in versions:  # один кузов — одна карточка, иначе дорестайлинг и рестайлинг займут два места
        if v.body_id not in seen:
            seen.add(v.body_id)
            v.parts = len(per_version[v.pk])
            picked.append(v)
    brands = list(Brand.objects.filter(pk__in=selectable_versions().values("body__model__brand_id"))
                  .order_by("sort", "name"))
    for brand in brands:
        brand.parts = len(per_brand.get(brand.pk, ()))
    return {"bodies": picked[:bodies], "brands": brands,
            "total_bodies": selectable_versions().values("body_id").distinct().count()}
