import json
from collections import OrderedDict
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Min, OuterRef, Q, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from cars import selection as car_selection
from cars.models import Restyling, selectable_versions
from catalog.models import Category, Compatibility, Product, ProductDependency, Publication, SaleEntry, SaleMode, Section
from catalog.services import (
    COMPAT_LABELS, active_sale_q, car_showcase, compat_for, filter_by_car, landing_showcase, search,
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
# Кадры static/video/hero-reel.mp4 — в том же порядке, что и подпись под роликом.
HERO_REEL = (
    ("bmw", "G30", Restyling.PRE),
    ("mercedes-benz", "W213", Restyling.REST),
    ("porsche", "9Y0", Restyling.REST),
)


def _matches_hero_reel(versions):
    if len(versions) != len(HERO_REEL):
        return False
    for version, (slug, code, restyling) in zip(versions, HERO_REEL):
        if (version.body.model.brand.slug, version.body.code, version.restyling) != (slug, code, restyling):
            return False
    return True


def home(request):
    selection = car_selection.from_request(request)
    customer = get_customer(request)
    garage_cars = list(customer.cars.select_related("version__body__model__brand")) if customer else []
    garage_car = next((c for c in garage_cars if selection and c.pk == selection.garage_car_id), None)
    featured_picks = False
    if selection:
        picks = []
        sale = list(storefront_products().filter(active_sale_q())[:4])
    else:
        sale = list(storefront_products().filter(active_sale_q())[:8])
        sale_ids = [p.pk for p in sale]
        featured_qs = storefront_products().filter(is_featured=True).exclude(pk__in=sale_ids)
        featured_picks = featured_qs.exists()
        picks = list(featured_qs[:8])
        if not picks:
            picks = list(storefront_products().exclude(pk__in=sale_ids).order_by("-published_at", "-id")[:12])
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
    hero_film = _matches_hero_reel(hero_versions)
    return render(request, "catalog/home.html", {
        "showcase": car_showcase(selection, limit=10) if selection else None,
        "hide_car_chip": True,  # машина уже показана в hero
        "hero_versions": hero_versions,
        "hero_film": hero_film,
        "garage_cars": garage_cars,
        "garage_car": garage_car,
        "picks": picks,
        "featured_picks": featured_picks,
        "sale_products": sale,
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
        products = products.filter(category=category)
        title = category.name
    elif request.GET.get("cat"):
        category = Category.objects.filter(slug=request.GET["cat"], is_active=True).first()
        if category:
            products = products.filter(category=category)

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
    materials = sorted(set(m for m in products.values_list("material", flat=True) if m))
    material = request.GET.get("material")
    if material:
        products = products.filter(material=material)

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
    if q:
        track(request, "search", query=q[:100], results=paginator.count)
        if paginator.count == 0:
            track(request, "empty_search", query=q[:100])

    section_for_cats = Section.PARTS if (sale or search_page) else section
    has_filters = any(request.GET.get(k) for k in ("q", "cat", "mode", "pmin", "pmax", "material"))
    indexable = not search_page and not request.GET and (category is None or category_slug)
    return render(request, "catalog/catalog.html", {
        "title": title,
        "section": None if (sale or search_page) else section,
        "is_sale": sale,
        "is_search": search_page,
        "category": category,
        "categories": Category.objects.filter(is_active=True, section=section_for_cats) if not search_page else [],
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
        "indexable": indexable,
        "canonical": request.build_absolute_uri(request.path),
    })


def bodykit(request, category_slug=None):
    return catalog(request, Section.BODYKIT, category_slug)


def sale(request):
    return catalog(request, sale=True)


def search_view(request):
    return catalog(request, search_page=True)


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


def select_car(request):
    """Выбор машины из подборщика: сохраняет выбор и ведёт в нужный раздел."""
    selection = car_selection.from_params(request.GET)
    target = request.GET.get("to", "parts")
    urls = {"parts": reverse("parts"), "bodykit": reverse("bodykit"), "sale": reverse("sale")}
    url = urls.get(target, reverse("parts"))
    if selection:
        car_selection.store(request, selection)
        track(request, "car_selected", car=selection.label)
        return redirect(f"{url}?{urlencode(selection.params())}")
    return redirect(url)
