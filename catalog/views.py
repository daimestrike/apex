import json
from collections import OrderedDict
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count, Min, OuterRef, Q, Subquery
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from cars import selection as car_selection
from cars.models import Restyling, selectable_versions
from catalog.models import Category, Compatibility, Product, ProductDependency, Publication, SaleEntry, SaleMode, Section
from catalog.services import (
    COMPAT_LABELS, active_sale_q, car_picker_page, car_showcase, compat_for, filter_by_car, landing_showcase, normalize_query,
    popular_models, search,
    storefront_products,
)
from core.services import available_methods, current_city, quote_delivery, rub_to_kop, track
from customers.services import get_customer, loyalty_state
from orders.cart import price_product

PAGE_SIZE = 24
SORTS = OrderedDict([
    ("new", ("Новинки", ["-published_at", "-id"])),
    ("price", ("Сначала дешевле", ["price", "id"])),
    ("-price", ("Сначала дороже", ["-price", "id"])),
    ("name", ("По названию", ["name"])),
])
FILTER_PARAMS = ("q", "cat", "mode", "pmin", "pmax", "material", "sort", "page")


# Первый экран главной: подписи деталей на «разобранной» машине (static/img/hero-tuning.jpg).
# Координаты — в пикселях исходного кадра 852×543: рамка подписи и точка начала текста (x, центр строки по y).
HERO_FRAME = (852, 543)
HERO_PARTS = [
    ("kapoty", ("Капот",), (41, 88, 162, 122), (98, 101.5)),
    ("reshetki", ("Решетка", "радиатора"), (56, 181, 189, 222), (120, 201.5)),
    ("vstavki-vozduhozabornikov", ("Жабры", "в передний", "бампер"), (29, 262, 157, 315), (87, 287.5)),
    ("guby-i-splittery", ("Губа", "переднего", "бампера"), (16, 364, 156, 415), (86, 387.5)),
    ("kryshki-zerkal", ("Крышки", "зеркал"), (674, 85, 810, 124), (741, 104.5)),
    ("spojlery", ("Спойлер",), (679, 149, 830, 186), (760, 167.5)),
    ("zhabry-i-nakladki-krylev", ("Жабры", "в передние", "крылья"), (697, 206, 834, 260), (759, 232.5)),
    ("diski", ("Диски",), (708, 305, 832, 349), (778, 325)),
    ("lezviya-porogov", ("Лезвия", "порогов"), (691, 409, 836, 455), (771, 431.5)),
]


def hero_parts():
    """Подписи деталей на первом экране со ссылками в категории; позиции — в процентах от кадра."""
    fw, fh = HERO_FRAME
    categories = {c.slug: c for c in Category.objects.filter(is_active=True, slug__in=[p[0] for p in HERO_PARTS])}
    items = []
    for slug, lines, (x0, y0, x1, y1), (tx, ty) in HERO_PARTS:
        w, h = x1 - x0, y1 - y0
        category = categories.get(slug)
        items.append({
            "lines": lines, "url": category.get_absolute_url() if category else "",
            "title": category.name if category else " ".join(lines),
            "box": f"left:{x0 / fw * 100:.2f}%;top:{y0 / fh * 100:.2f}%;width:{w / fw * 100:.2f}%;height:{h / fh * 100:.2f}%",
            "text": f"left:{(tx - x0) / w * 100:.1f}%;top:{(ty - y0) / h * 100:.1f}%",
        })
    return items


def home(request):
    if request.GET.get("car") == "reset":
        car_selection.store(request, None)
        return redirect("home")
    selection = car_selection.from_request(request)
    customer = get_customer(request)
    garage_cars = list(customer.cars.select_related("version__body__model__brand")) if customer else []
    garage_car = next((c for c in garage_cars if selection and c.pk == selection.garage_car_id), None)
    picks = [] if selection else list(storefront_products().filter(is_featured=True)[:8])
    sale = storefront_products().filter(active_sale_q())
    if selection:
        sale = filter_by_car(sale, selection)
    sale = sale[:4]
    categories = Category.objects.filter(is_active=True, section=Section.PARTS)
    hero_versions = []
    if not selection:
        # Показываем настоящие фото только опубликованных веток справочника.
        # Если фото ещё не загружены, оставляем рабочий первый экран без демо-рендера.
        photos = selectable_versions().exclude(photo="").select_related("body__model__brand")
        preferred = Q(body__model__brand__slug="bmw", body__code="G30", restyling=Restyling.PRE)
        preferred |= Q(body__model__brand__slug="mercedes-benz", body__code="W213", restyling=Restyling.REST)
        preferred |= Q(body__model__brand__slug="porsche", body__code="9Y0", restyling=Restyling.REST)
        hero_versions = list(photos.filter(preferred).order_by("body__model__brand__name", "pk")[:3])
        # Установки со своим справочником тоже получают фото, без привязки к демо-кодам.
        if len(hero_versions) < 3:
            hero_versions += list(photos.exclude(pk__in=[v.pk for v in hero_versions])[:3 - len(hero_versions)])
    return render(request, "catalog/home.html", {
        "showcase": car_showcase(selection, limit=10) if selection else None,
        "hide_car_chip": True,  # машина уже показана в hero
        "hero_versions": hero_versions,
        "hero_parts": [] if selection else hero_parts(),
        "popular": None if selection else popular_models(),
        "garage_cars": garage_cars,
        "garage_car": garage_car,
        "picks": picks,
        "sale_products": _with_compat(list(sale), selection),
        "categories": categories,
        "bodykit_categories": Category.objects.filter(is_active=True, section=Section.BODYKIT),
        "brands": car_selection.picker_brands(),
        "selection": selection,
        "landing": None if selection else landing_showcase(),
    })


def _with_compat(products, selection):
    for product in products:
        product.compat = compat_for(product, selection) if selection else None
    return products


def _resolve_selection(request):
    """Машина из URL; если в URL её нет — из сессии (с редиректом, чтобы состояние было в URL)."""
    if request.GET.get("car") == "reset":
        car_selection.store(request, None)
        params = request.GET.copy()
        for key in car_selection.PARAMS + ("car",):
            params.pop(key, None)
        return None, redirect(request.path + (f"?{params.urlencode()}" if params else ""))
    selection = car_selection.from_params(request.GET)
    if selection:
        previous = car_selection.from_request(request)
        if previous and previous.params() == selection.params():
            selection.garage_car_id = previous.garage_car_id
        else:
            track(request, "car_selected", car=selection.label)
        car_selection.store(request, selection)
        return selection, None
    if "brand" in request.GET and not request.GET.get("brand") and not request.GET.get("ver"):
        car_selection.store(request, None)  # в подборщике явно выбрано «без автомобиля»
        return None, None
    stored = car_selection.from_request(request)
    if stored and not any(k in request.GET for k in car_selection.PARAMS):
        params = request.GET.copy()
        for key, value in stored.params().items():
            params[key] = value
        return None, redirect(f"{request.path}?{params.urlencode()}")
    return None, None


def _category_chips(base, section, current):
    """Чипы категорий со счётчиком товаров с учётом машины и фильтров. Пустые категории не показываем — они вели
    бы на пустую страницу; текущая остаётся, даже если в ней ничего нет."""
    counts = dict(base.order_by().values("category").annotate(n=Count("pk", distinct=True)).values_list("category", "n"))
    chips = []
    for c in Category.objects.filter(is_active=True, section=section):
        c.count = counts.get(c.pk, 0)
        if c.count or (current and current.pk == c.pk):
            chips.append(c)
    return chips, sum(counts.values())


def _rub(value):
    try:
        return f"{int(float(value)):,}".replace(",", "\u00a0")
    except (TypeError, ValueError, OverflowError):
        return None


def _active_filters(request, sale_category=None):
    """Включённые фильтры для плашек над товарами: подпись и ссылка без этого фильтра."""
    labels = {
        "mode": lambda v: dict(SaleMode.choices).get(v),
        "pmin": lambda v: f"от {_rub(v)} ₽" if _rub(v) else None,
        "pmax": lambda v: f"до {_rub(v)} ₽" if _rub(v) else None,
        "material": lambda v: v,
        "cat": lambda v: sale_category.name if sale_category else None,
    }
    chips = []
    for key, label in labels.items():
        value = request.GET.get(key, "").strip()
        text = label(value) if value else None
        if not text:
            continue
        params = request.GET.copy()
        params.pop(key, None)
        params.pop("page", None)
        chips.append({"label": text, "url": f"{request.path}?{params.urlencode()}" if params else request.path})
    return chips


def catalog(request, section=Section.PARTS, category_slug=None, sale=False, search_page=False):
    selection, response = _resolve_selection(request)
    if response:
        return response

    products = storefront_products()
    category = None
    title = "Поиск по каталогу" if search_page else ("Распродажа" if sale else Section(section).label)
    if sale:
        now = timezone.now()
        position = SaleEntry.objects.filter(product=OuterRef("pk"), is_published=True, starts_at__lte=now).filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=now)
        ).order_by("position").values("position")[:1]
        products = products.filter(active_sale_q()).annotate(sale_position=Subquery(position))
    elif not search_page:
        products = products.filter(section=section)
        # Боди киты продаются только под заказ (FR20).
        if section == Section.BODYKIT:
            products = products.filter(sale_mode=SaleMode.ON_ORDER)

    if category_slug:
        category = get_object_or_404(Category, slug=category_slug, is_active=True, section=section)
        title = category.name
    elif request.GET.get("cat"):
        category = Category.objects.filter(slug=request.GET["cat"], is_active=True).first()

    if selection:
        products = filter_by_car(products, selection)

    q = request.GET.get("q", "").strip()
    if q:
        products = search(products, q)
    mode = request.GET.get("mode")
    if mode in SaleMode.values:
        products = products.filter(sale_mode=mode)
    try:
        pmin = rub_to_kop(request.GET.get("pmin"))
        pmax = rub_to_kop(request.GET.get("pmax"))
    except Exception:
        pmin = pmax = None
    if pmin:
        products = products.filter(price__gte=pmin)
    if pmax:
        products = products.filter(price__lte=pmax)
    in_category = products.filter(category=category) if category else products
    materials = sorted(set(m for m in in_category.values_list("material", flat=True) if m))
    material = request.GET.get("material")
    if material:
        products = products.filter(material=material)
    # Все фильтры, кроме категории: по ним считаются цифры в чипах категорий.
    base = products
    if category:
        products = products.filter(category=category)

    sort = request.GET.get("sort", "new")
    if sort not in SORTS:
        sort = "new"
    order = SORTS[sort][1]
    if sale and sort == "new":
        order = ["sale_position", "-id"]
    products = products.order_by(*order).distinct()

    paginator = Paginator(products, PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page"))
    items = _with_compat(list(page.object_list), selection)
    elsewhere = 0
    if q:
        track(request, "search", query=q[:100], results=paginator.count)
        if paginator.count == 0:
            track(request, "empty_search", query=q[:100])
            # Пусто для выбранной машины — но, может быть, есть для других: говорим об этом, а не «ничего нет».
            if selection:
                elsewhere = search(storefront_products(), q).count()

    section_for_cats = Section.PARTS if (sale or search_page) else section
    categories, total = ([], 0) if search_page else _category_chips(base, section_for_cats, category)
    has_filters = any(request.GET.get(k) for k in ("q", "cat", "mode", "pmin", "pmax", "material"))
    indexable = not search_page and not request.GET and (category is None or category_slug)
    return render(request, "catalog/catalog.html", {
        "title": title,
        "section": None if (sale or search_page) else section,
        "is_sale": sale,
        "is_search": search_page,
        "category": category,
        "categories": categories,
        "categories_total": total,
        "active_filters": _active_filters(request, category if sale else None),
        "selection": selection,
        "brands": car_selection.picker_brands(),
        "page": page,
        "products": items,
        "count": paginator.count,
        "sorts": [(k, v[0]) for k, v in SORTS.items()],
        "sort": sort,
        "materials": materials,
        "has_filters": has_filters,
        "q": q,
        "elsewhere": elsewhere,
        "indexable": indexable,
        "canonical": request.build_absolute_uri(request.path),
    })


def bodykit(request, category_slug=None):
    return catalog(request, Section.BODYKIT, category_slug)


def sale(request):
    return catalog(request, sale=True)


def search_view(request):
    return catalog(request, search_page=True)


SUGGEST_PRODUCTS = 6


def search_suggest(request):
    """Подсказки под строкой поиска в шапке: товары (с совместимостью для выбранной машины), машины, категории."""
    q = request.GET.get("q", "").strip()[:80]
    if len(q) < 2:
        return HttpResponse("")
    selection = car_selection.from_request(request)
    found = search(storefront_products(), q)
    total = found.count()
    products = _with_compat(list(
        found.select_related("category").prefetch_related("images", "compatibility").order_by("-id")[:SUGGEST_PRODUCTS * 4]
    ), selection)
    # Для выбранной машины сначала то, что к ней подходит.
    rank = {"confirmed": 0, "universal": 1, "needs_check": 2}
    products.sort(key=lambda p: rank.get(p.compat["status"], 3) if p.compat else 0)
    products = products[:SUGGEST_PRODUCTS]
    tokens = [t for t in normalize_query(q).replace("ё", "е").split() if t]
    with_goods = storefront_products().values("category_id")
    categories = [c for c in Category.objects.filter(is_active=True, pk__in=with_goods).order_by("section", "sort", "name")
                  if all(t in c.name.lower().replace("ё", "е") for t in tokens)][:3]
    cars = car_picker_page({"q": q})["results"][:3]
    return render(request, "includes/search_suggest.html", {
        "q": q, "products": products, "total": total, "categories": categories, "cars": cars, "selection": selection,
    })


def product_detail(request, slug):
    product = get_object_or_404(
        Product.objects.select_related("category", "manufacturer").prefetch_related(
            "images", "compatibility__version__body__model__brand"
        ),
        slug=slug,
    )
    preview = False
    if product.publication == Publication.ARCHIVED and not request.user.is_staff:
        return render(request, "catalog/gone.html", {"product": product}, status=410)
    if product.publication != Publication.PUBLISHED or not product.category.is_active:
        if not request.user.is_staff:
            raise Http404
        preview = True

    selection = car_selection.from_params(request.GET) or car_selection.from_request(request)
    compat = compat_for(product, selection)
    customer = get_customer(request)
    loyalty = loyalty_state(customer)
    priced = price_product(product, loyalty.percent, loyalty.rule)

    groups = OrderedDict()
    for link in sorted(product.compatibility.all(), key=lambda c: c.version.full_name):
        if link.status not in Compatibility.LISTED or not link.version.is_selectable():
            continue
        groups.setdefault(link.version.brand.name, []).append(link)

    deps = ProductDependency.objects.filter(
        product=product, depends_on__publication=Publication.PUBLISHED
    ).select_related("depends_on")
    city = current_city(request)
    quotes = [quote_delivery(city, m, [(product, 1)]) for m in available_methods(city)]

    # Машина из гаража: деталь можно положить в её проект прямо отсюда.
    garage_car = None
    if customer and selection and selection.garage_car_id and compat and compat["status"] in ("confirmed", "universal"):
        garage_car = customer.cars.filter(pk=selection.garage_car_id).select_related("version__body").first()
        if garage_car:
            garage_car.has_product = garage_car.project.filter(product=product).exists()

    related = storefront_products().filter(category=product.category).exclude(pk=product.pk)
    if selection:
        related = filter_by_car(related, selection)
    track(request, "product_view", sku=product.sku)
    return render(request, "catalog/product.html", {
        "product": product,
        "preview": preview,
        "selection": selection,
        "compat": compat,
        "compat_label": COMPAT_LABELS.get(compat["status"]) if compat else "",
        "compat_groups": groups,
        "garage_car": garage_car,
        "priced": priced,
        "loyalty": loyalty,
        "old_price": product.display_old_price(),
        "sale": product.active_sale(),
        "required": [d for d in deps if d.kind == ProductDependency.Kind.REQUIRED],
        "recommended": [d for d in deps if d.kind == ProductDependency.Kind.RECOMMENDED],
        "quotes": quotes,
        "city": city,
        "related": _with_compat(list(related[:4]), selection),
        "jsonld": json.dumps(_jsonld(request, product), ensure_ascii=False),
    })


def _jsonld(request, product):
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product.name,
        "sku": product.sku,
        "description": product.seo_description or product.description[:300],
        "category": product.category.name,
    }
    cover = product.cover
    if cover:
        data["image"] = request.build_absolute_uri(cover.image.url)
    if product.manufacturer:
        data["brand"] = {"@type": "Brand", "name": product.manufacturer.name}
    price = product.current_price()
    if price:
        data["offers"] = {
            "@type": "Offer",
            "priceCurrency": "RUB",
            "price": f"{price / 100:.2f}",
            "availability": "https://schema.org/InStock" if product.sale_mode == SaleMode.IN_STOCK
            else "https://schema.org/PreOrder",
            "url": request.build_absolute_uri(product.get_absolute_url()),
        }
    return data


def car_picker(request):
    """«Подбор по авто»: марка → модель → кузов и рестайлинг; выбранная версия ведёт в каталог деталей."""
    if request.GET.get("reset"):
        car_selection.store(request, None)
        return redirect("car_picker")
    customer = get_customer(request)
    garage_cars = list(customer.cars.select_related("version__body__model__brand")) if customer else []
    page = car_picker_page(request.GET)
    # Куда вести после выбора версии: раздел, из которого пришли к подбору (по умолчанию — запчасти).
    targets = ("parts", "bodykit", "sale", "home") + (("garage",) if customer else ())
    to = request.GET.get("to") if request.GET.get("to") in targets else "parts"
    to_q = "" if to == "parts" else f"?to={to}"
    if to == "garage" and request.GET.get("edit"):
        # Смена кузова у машины из гаража: после выбора версии вернёмся в её карточку, а не создадим новую.
        car = customer.cars.filter(pk=request.GET["edit"]).first()
        request.session["garage_edit"] = car.pk if car else None
    credits = page["results"] if page["results"] is not None else (page["bodies"] or page["models"] or page["brands"])
    return render(request, "catalog/car_picker.html", {
        **page,
        "selection": car_selection.from_request(request),
        "garage_cars": garage_cars,
        "popular": popular_models()["cards"][:8] if page["step"] == 1 and not page["q"] else [],
        "credits": [c for c in credits if getattr(c, "pic_credit", "")],
        "hide_car_chip": True,
        "to": to, "to_q": to_q, "to_amp": to_q.replace("?", "&"),
    })


def select_car(request):
    """Выбор машины из подборщика: сохраняет выбор и ведёт в нужный раздел."""
    selection = car_selection.from_params(request.GET)
    target = request.GET.get("to", "parts")
    if target == "garage" and get_customer(request):
        # Подбор для гаража: точная версия уходит в форму машины; выбор в шапке не меняется, пока машину не сохранят.
        if not (selection and selection.is_exact):
            return redirect(f"{reverse('car_picker')}?to=garage")
        edit = request.session.pop("garage_edit", None)
        if edit and get_customer(request).cars.filter(pk=edit).exists():
            return redirect(f"{reverse('garage_edit', args=[edit])}?ver={selection.version.pk}")
        return redirect(f"{reverse('garage_add')}?ver={selection.version.pk}")
    urls = {"home": reverse("home"), "parts": reverse("parts"), "bodykit": reverse("bodykit"), "sale": reverse("sale")}
    url = urls.get(target, reverse("parts"))
    # Возврат туда, откуда выбирали машину (например, в карточку товара) — только внутри сайта.
    next_url = request.GET.get("next", "")
    safe_next = next_url.startswith("/") and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    if selection:
        car_selection.store(request, selection)
        track(request, "car_selected", car=selection.label)
        if safe_next:
            return redirect(next_url)
        return redirect(url if target == "home" else f"{url}?{urlencode(selection.params())}")
    return redirect(next_url if safe_next else url)
