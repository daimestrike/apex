import re
from dataclasses import dataclass, field

from django.db.models import BigIntegerField, Case, Count, Exists, F, OuterRef, Prefetch, Q, Subquery, When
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


def with_current_price(qs, now=None):
    """Добавляет alias effective_price — цена с учётом действующей распродажи.

    Сортировка и фильтр по цене должны видеть ту же цену, что и карточка товара, а не базовый прайс:
    иначе на распродаже «сначала дешевле» ставит вперёд товар, который на самом деле дороже.
    """
    now = now or timezone.now()
    sale_price = (
        SaleEntry.objects.filter(product=OuterRef("pk"), is_published=True, starts_at__lte=now)
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now))
        .order_by("sale_price")
        .values("sale_price")[:1]
    )
    return qs.alias(sale_price=Subquery(sale_price, output_field=BigIntegerField())).alias(
        effective_price=Case(
            When(sale_price__gt=0, sale_price__lt=F("price"), then=F("sale_price")),
            default=F("price"),
            output_field=BigIntegerField(),
        )
    )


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
    categories: list[tuple] = field(default_factory=list)  # (категория, количество, ссылка с машиной)
    picks: list[Product] = field(default_factory=list)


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
    synonyms = {s.term.lower(): s.replacement.lower() for s in SearchSynonym.objects.all()}
    return " ".join(synonyms.get(word, word) for word in re.split(r"\s+", q))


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


def part_sets_by_version():
    """Опубликованные детали, подходящие каждой выбираемой версии кузова: {version_id: {product_id, …}}."""
    from cars.models import selectable_versions

    links = (Compatibility.objects.filter(status__in=Compatibility.LISTED, product__in=Product.objects.published())
             .filter(version__in=selectable_versions()))
    parts = {}
    for version_id, product_id in links.values_list("version_id", "product_id"):
        parts.setdefault(version_id, set()).add(product_id)
    return parts


def parts_by_version():
    """Сколько опубликованных деталей подходит каждой выбираемой версии кузова: {version_id: число}."""
    return {version_id: len(products) for version_id, products in part_sets_by_version().items()}


def popular_models(per_brand=8, brands=5):
    """«Популярные модели» на главной: по одной карточке на кузов с фото, до per_brand на марку; сначала кузова,
    под которые больше деталей. Плюс марки для фильтра — самые представленные."""
    from cars.models import selectable_versions

    parts = parts_by_version()
    versions = list(selectable_versions().exclude(photo="").select_related("body__model__brand"))
    # Демо-рендеры (seed_apex) не смешиваем с настоящими фото, если настоящих хватает на ряд.
    real = [v for v in versions if "demo-" not in v.photo.name]
    versions = real if len(real) >= 4 else versions
    versions.sort(key=lambda v: (-parts.get(v.pk, 0), v.body.model.brand.sort, v.body.model.brand.name,
                                 v.body.model.name, v.body.code, v.restyling != "rest"))
    by_brand = {}
    seen = set()
    for v in versions:
        if v.body_id in seen:
            continue
        seen.add(v.body_id)
        v.parts = parts.get(v.pk, 0)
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


SEARCH_SPLIT = re.compile(r"[\s,;/]+")


def car_picker_page(data):
    """Страница «Подбор по авто»: марка → модель → кузов с рестайлингом, плюс поиск по названию и коду кузова.

    Возвращает шаг (1 — марки, 2 — модели марки, 3 — кузова модели) и всё для него. Марка с одной моделью
    сразу открывает кузова. Скрытые ветки справочника не показываются и по прямой ссылке."""
    from cars.models import _years, selectable_versions

    part_sets = part_sets_by_version()
    versions = sorted(selectable_versions().select_related("body__model__brand"),
                      key=lambda v: (v.sort, v.year_from or 0, v.pk))
    tree = {}  # brand_id → model_id → body_id → [versions]
    nodes = {}
    for v in versions:
        body, model, brand = v.body, v.body.model, v.body.model.brand
        nodes.setdefault(("brand", brand.pk), brand)
        nodes.setdefault(("model", model.pk), model)
        nodes.setdefault(("body", body.pk), body)
        v.part_ids = part_sets.get(v.pk, set())
        v.parts = len(v.part_ids)
        tree.setdefault(brand.pk, {}).setdefault(model.pk, {}).setdefault(body.pk, []).append(v)

    def body_card(body_id, model_versions):
        body = nodes[("body", body_id)]
        body.vers = model_versions[body_id]
        body.part_ids = set().union(*(v.part_ids for v in body.vers))
        body.parts = len(body.part_ids)
        # Фото: настоящее, потом демо-рендер, потом рисунок кузова.
        with_photo = [v for v in body.vers if v.photo]
        real = [v for v in with_photo if "demo-" not in v.photo.name]
        pic = (real or with_photo or [None])[0]
        body.pic = pic.photo if pic else next((v.image for v in body.vers if v.image), None)
        body.pic_credit = pic.photo_credit if pic else ""
        body.pic_url = pic.photo_url if pic else ""
        body.is_scene = bool(pic and pic.photo_credit)
        return body

    def bodies_of(brand_id, model_id):
        bodies = tree[brand_id][model_id]
        cards = [body_card(body_id, bodies) for body_id in bodies]
        return sorted(cards, key=lambda b: (b.sort, -(b.year_from or 0), b.code))

    def model_card(brand_id, model_id):
        model = nodes[("model", model_id)]
        model.cards = bodies_of(brand_id, model_id)
        model.parts = len(set().union(*(b.part_ids for b in model.cards)))
        starts = [b.year_from for b in model.cards if b.year_from]
        ends = [b.year_to for b in model.cards if b.year_from]
        # Хоть один кузов ещё выпускается — «с 2013», иначе «2013–2020».
        model.years = _years(min(starts) if starts else None, None if None in ends else max(ends, default=None))
        cover = next((b for b in model.cards if b.pic), None)
        model.pic = cover.pic if cover else None
        model.is_scene = bool(cover and cover.is_scene)
        model.pic_credit = cover.pic_credit if cover else ""
        model.pic_url = cover.pic_url if cover else ""
        model.code = cover.code if cover else ""
        return model

    def models_of(brand_id):
        cards = [model_card(brand_id, model_id) for model_id in tree[brand_id]]
        return sorted(cards, key=lambda m: (m.sort, m.name))

    brands = []
    for brand_id in tree:
        brand = nodes[("brand", brand_id)]
        brand.models_count = len(tree[brand_id])
        brand.bodies_count = sum(len(bodies) for bodies in tree[brand_id].values())
        brand.parts = len(set().union(*(v.part_ids for bodies in tree[brand_id].values() for vs in bodies.values() for v in vs)))
        # Обложка марки — настоящее фото кузова, под который больше всего деталей.
        covers = [v for bodies in tree[brand_id].values() for vs in bodies.values() for v in vs if v.photo]
        covers.sort(key=lambda v: ("demo-" in v.photo.name, -v.parts, -(v.year_from or 0)))
        cover = covers[0] if covers else None
        brand.pic = cover.photo if cover else None
        brand.is_scene = bool(cover and cover.photo_credit)
        brand.pic_credit = cover.photo_credit if cover else ""
        brand.pic_url = cover.photo_url if cover else ""
        brand.code = cover.body.code if cover else ""
        brands.append(brand)
    brands.sort(key=lambda b: (b.sort, b.name))

    result = {"step": 1, "brands": brands, "brand": None, "model": None, "models": [], "bodies": [],
              "single_model": False, "q": (data.get("q") or "").strip()[:80], "results": None}
    if result["q"]:
        tokens = [t for t in SEARCH_SPLIT.split(result["q"].lower().replace("ё", "е")) if t]
        # Год выпуска («x5 2019») сверяется с годами кузова, а не ищется в тексте.
        this_year = timezone.now().year
        years = [int(t) for t in tokens if t.isdigit() and len(t) == 4 and 1950 <= int(t) <= this_year + 1]
        tokens = [t for t in tokens if not (t.isdigit() and len(t) == 4 and int(t) in years)]
        found = []
        for brand_id, models in tree.items():
            brand = nodes[("brand", brand_id)]
            for model_id, bodies in models.items():
                model = nodes[("model", model_id)]
                for body_id in bodies:
                    body = nodes[("body", body_id)]
                    text = f"{brand.name} {brand.aliases} {brand.slug} {model.name} {model.aliases} {body.code} {body.title}".lower().replace("ё", "е")
                    words = SEARCH_SPLIT.split(text)
                    # Короткое слово («5», «e») — только начало слова: иначе «5» находит X5 и G15.
                    if not all(any(w.startswith(t) for w in words) if len(t) <= 2 else t in text for t in tokens):
                        continue
                    if years:
                        # Годы версий точнее годов кузова (рестайлинг мог выйти позже).
                        spans = [(v.year_from or body.year_from, v.year_to or body.year_to) for v in bodies[body_id]]
                        if not all(any(start and start <= y <= (end or this_year + 1) for start, end in spans) for y in years):
                            continue
                    found.append(body_card(body_id, bodies))
        found.sort(key=lambda b: (-b.parts, b.model.brand.sort, b.model.brand.name, b.model.name, -(b.year_from or 0)))
        result["results"] = found[:24]
        result["results_total"] = len(found)
        return result

    brand = next((b for b in brands if b.slug == data.get("brand")), None)
    if brand is None:
        return result
    result.update(step=2, brand=brand, models=models_of(brand.pk))
    model = None
    try:
        model = next((m for m in result["models"] if m.pk == int(data.get("model") or 0)), None)
    except (TypeError, ValueError):
        model = None
    if model is None and len(result["models"]) == 1:
        model, result["single_model"] = result["models"][0], True
    if model is not None:
        result.update(step=3, model=model, bodies=model.cards)
    return result
