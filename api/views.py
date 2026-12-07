"""REST API v1 для iOS-приложения APEX."""
import secrets
from datetime import date

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from api.auth import api_view, get_api_customer, parse_json, throttled, too_many
from api.models import AuthToken, GarageTuningPreset, PushDevice
from api.push import queue_push
from api.serializers import (
    abs_url,
    serialize_category,
    serialize_city,
    serialize_customer,
    serialize_garage_car,
    serialize_lead,
    serialize_notification,
    serialize_order,
    serialize_product,
    serialize_tuning_preset,
    serialize_version,
)
from cars.models import selectable_versions
from cars.selection import CarSelection
from catalog.models import Category, Product, SaleMode, Section
from catalog.services import (
    active_sale_q,
    car_picker_page,
    car_showcase,
    compat_for,
    filter_by_car,
    popular_models,
    search,
    storefront_products,
    with_current_price,
)
from core.models import City, DeliveryMethod, ShopSettings
from core.consent import record_consent
from core.services import available_methods, format_rub, normalize_phone, queue_email
from crm import telegram
from crm.models import Lead, PartnerApplication
from crm.views_public import LEAD_KINDS
from customers.garage import build_project, fits, garage_state, ordered_items, project_lead, selection_for
from customers.models import Address, CarLogEntry, Customer, GarageCar, Notification, ProjectItem
from customers.services import delete_account, loyalty_state
from orders import cart as cart_service
from orders import payments as payment_service
from orders import services as order_service
from orders.models import Cart, CartItem, Order


CONSENT_ERROR = ("Нужно согласие на обработку персональных данных — отметьте галочку. "
                 "Текст согласия: https://apex-style.ru/consent/")

def _customer_cart(customer, create=False):
    if customer is None:
        return None
    cart = Cart.objects.filter(customer=customer).order_by("-updated").first()
    if cart is None and create:
        cart = Cart.objects.create(customer=customer)
    return cart


def _selection_from_version(version_id):
    if not version_id:
        return None
    try:
        vid = int(version_id)
    except (TypeError, ValueError):
        return None
    version = selectable_versions().select_related("body__model__brand").filter(pk=vid).first()
    if version is None:
        return None
    body = version.body
    return CarSelection(body.model.brand, body.model, body, version)


# ---------------------------------------------------------------------------
# Bootstrap & Health
# ---------------------------------------------------------------------------


@api_view(["GET"])
def bootstrap(request):
    shop = ShopSettings.get()
    customer = get_api_customer(request)
    cities = [serialize_city(c) for c in City.objects.filter(is_active=True)]
    unread = Notification.objects.filter(customer=customer, read_at__isnull=True).count() if customer else 0
    cart = _customer_cart(customer)
    cart_qty = sum(cart.items.values_list("qty", flat=True)) if cart else 0
    primary_car = customer.primary_car if customer else None
    popular = popular_models(per_brand=4, brands=5)

    return JsonResponse({
        "shop": {
            "company_name": shop.company_name,
            "tagline": shop.tagline,
            "phone": shop.phone,
            "email": shop.email,
            "address": shop.address,
            "working_hours": shop.working_hours,
            "response_promise": shop.response_promise,
            "about_text": shop.about_text,
            "partners_text": shop.partners_text,
            "online_payment_enabled": payment_service.online_enabled(),
        },
        "cities": cities,
        "delivery_methods": [{"code": m.value, "label": m.label} for m in DeliveryMethod],
        "lead_kinds": [
            {"code": k, "title": LEAD_KINDS[k]["title"], "card": LEAD_KINDS[k]["card"], "lead": LEAD_KINDS[k]["lead"],
             "task_placeholder": LEAD_KINDS[k]["task"]}
            for k in Lead.Kind.values
        ],
        "authenticated": bool(customer),
        "customer": serialize_customer(customer, loyalty_state(customer)) if customer else None,
        "primary_car": serialize_garage_car(request, primary_car) if primary_car else None,
        "unread_notifications": unread,
        "cart_count": cart_qty,
        "popular_versions": [serialize_version(request, v) for v in popular["cards"][:8]],
    })


# ---------------------------------------------------------------------------
# Auth & Profile
# ---------------------------------------------------------------------------


@api_view(["POST"])
def auth_login(request):
    data = parse_json(request)
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    device_name = (data.get("device_name") or "iPhone")[:120]
    # Подбор пароля: не больше 10 попыток за 15 минут с одного адреса и на один email.
    if throttled(request, "login", 10, 900) or throttled(request, "login-email", 10, 900, extra=email):
        return too_many()

    user = authenticate(request, username=email, password=password)
    if user is None:
        return JsonResponse({"error": "Неверный email или пароль"}, status=400)

    raw_token = AuthToken.issue(user, device_name)
    request.user = user
    customer = get_api_customer(request)
    return JsonResponse({
        "token": raw_token,
        "customer": serialize_customer(customer, loyalty_state(customer)),
    })


@api_view(["POST"])
def auth_register(request):
    data = parse_json(request)
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    name = (data.get("name") or "").strip()[:120]
    phone_raw = (data.get("phone") or "").strip()
    city_id = data.get("city_id")
    device_name = (data.get("device_name") or "iPhone")[:120]

    if throttled(request, "register", 5, 3600):
        return too_many()
    if not email or "@" not in email:
        return JsonResponse({"error": "Укажите корректный email"}, status=400)
    if data.get("pd_consent") is not True:
        return JsonResponse({"error": CONSENT_ERROR, "code": "pd_consent_required"}, status=400)
    try:
        validate_password(password, get_user_model()(username=email, email=email, first_name=name))
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    if not name:
        return JsonResponse({"error": "Укажите ваше имя"}, status=400)
    phone = ""
    if phone_raw:
        phone = normalize_phone(phone_raw)
        if not phone:
            return JsonResponse({"error": "Укажите российский номер телефона в формате +7XXXXXXXXXX"}, status=400)

    User = get_user_model()
    if User.objects.filter(username__iexact=email).exists() or User.objects.filter(email__iexact=email).exists():
        return JsonResponse({"error": "Пользователь с таким email уже зарегистрирован"}, status=400)

    city = City.objects.filter(pk=city_id, is_active=True).first() if city_id else City.objects.filter(is_active=True).first()
    with transaction.atomic():
        user = User.objects.create_user(username=email, email=email, password=password, first_name=name[:30])
        # Email подтверждается только по ссылке из письма: подтверждённый адрес открывает гостевые заказы,
        # оформленные на него, — иначе их забрал бы любой, кто зарегистрируется с чужим email.
        customer = Customer.objects.create(user=user, name=name, email=email, phone=phone, city=city)
        record_consent(request, customer, "register")
        raw_token = AuthToken.issue(user, device_name)
    from customers.views import queue_email_confirmation

    queue_email_confirmation(request, customer)
    return JsonResponse({
        "token": raw_token,
        "customer": serialize_customer(customer, loyalty_state(customer)),
    }, status=201)


@api_view(["POST"], require_auth=True)
def auth_logout(request):
    token_obj = getattr(request, "auth_token", None)
    if token_obj is not None:
        token_obj.delete()
    return JsonResponse({"ok": True})


@api_view(["POST"], require_auth=True)
def auth_delete(request):
    """Удаление аккаунта из приложения (App Store 5.1.1(v)). Пароль подтверждает, что удаляет сам владелец."""
    data = parse_json(request)
    if throttled(request, "account-delete", 5, 900):
        return too_many()
    user = request.user
    if not user.check_password(data.get("password") or ""):
        return JsonResponse({"error": "Неверный пароль", "code": "wrong_password"}, status=400)
    if user.is_staff:
        return JsonResponse({"error": "Аккаунт сотрудника удаляет администратор в CRM", "code": "staff_account"},
                            status=400)
    customer = get_api_customer(request)
    if customer is not None:
        delete_account(customer)
    else:
        user.delete()
    return JsonResponse({"ok": True})


@api_view(["GET", "PATCH"], require_auth=True)
def profile(request):
    customer = get_api_customer(request)
    if request.method == "PATCH":
        data = parse_json(request)
        if "name" in data and str(data["name"]).strip():
            customer.name = str(data["name"]).strip()[:120]
        if "phone" in data:
            raw = str(data["phone"] or "").strip()
            if raw:
                norm = normalize_phone(raw)
                if not norm:
                    return JsonResponse({"error": "Некорректный формат телефона"}, status=400)
                customer.phone = norm
        if "city_id" in data:
            city = City.objects.filter(pk=data["city_id"], is_active=True).first()
            if city:
                customer.city = city
        for flag in ("notify_new", "notify_stock", "notify_sale"):
            if flag in data:
                setattr(customer, flag, bool(data[flag]))
        customer.save()
    return JsonResponse({"customer": serialize_customer(customer, loyalty_state(customer))})


@api_view(["POST", "DELETE"], require_auth=True)
def addresses(request, pk=None):
    customer = get_api_customer(request)
    if request.method == "DELETE":
        addr = get_object_or_404(Address, pk=pk, customer=customer)
        addr.delete()
        return JsonResponse({"ok": True})
    data = parse_json(request)
    city = City.objects.filter(pk=data.get("city_id"), is_active=True).first() or customer.city
    address_text = (data.get("address") or "").strip()[:255]
    if not city or not address_text:
        return JsonResponse({"error": "Укажите город и адрес"}, status=400)
    is_default = bool(data.get("is_default", not customer.addresses.exists()))
    if is_default:
        customer.addresses.update(is_default=False)
    addr = Address.objects.create(
        customer=customer,
        city=city,
        address=address_text,
        recipient=(data.get("recipient") or customer.name)[:120],
        phone=normalize_phone(data.get("phone") or customer.phone or "") or "",
        is_default=is_default,
    )
    return JsonResponse({"id": addr.pk, "customer": serialize_customer(customer, loyalty_state(customer))}, status=201)


# ---------------------------------------------------------------------------
# Cars Reference & Picker
# ---------------------------------------------------------------------------


@api_view(["GET"])
def cars_brands(request):
    picker = car_picker_page({})
    return JsonResponse({"brands": [
        {"id": b.pk, "name": b.name, "slug": b.slug, "models_count": b.models_count,
         "bodies_count": b.bodies_count, "parts_count": b.parts, "cover_url": abs_url(request, b.pic)}
        for b in picker["brands"]
    ]})


@api_view(["GET"])
def cars_models(request):
    brand_slug = request.GET.get("brand", "")
    picker = car_picker_page({"brand": brand_slug})
    return JsonResponse({"models": [
        {"id": m.pk, "name": m.name, "years": m.years, "parts_count": m.parts,
         "cover_url": abs_url(request, m.pic), "bodies_count": len(m.cards)}
        for m in picker["models"]
    ]})


@api_view(["GET"])
def cars_bodies(request):
    brand_slug = request.GET.get("brand", "")
    model_id = request.GET.get("model", "")
    picker = car_picker_page({"brand": brand_slug, "model": model_id})
    return JsonResponse({"bodies": [
        {"id": b.pk, "code": b.code, "title": b.title, "years": b.years, "parts_count": b.parts,
         "cover_url": abs_url(request, b.pic),
         "versions": [{**serialize_version(request, v), "parts_count": v.parts} for v in b.vers]}
        for b in picker["bodies"]
    ]})


@api_view(["GET"])
def cars_search(request):
    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse({"results": []})
    picker = car_picker_page({"q": q})
    return JsonResponse({"results": [
        {"id": b.pk, "brand_name": b.model.brand.name, "model_name": b.model.name,
         "code": b.code, "title": b.title, "years": b.years, "parts_count": b.parts,
         "cover_url": abs_url(request, b.pic),
         "versions": [{**serialize_version(request, v), "parts_count": v.parts} for v in b.vers]}
        for b in (picker["results"] or [])
    ]})


# ---------------------------------------------------------------------------
# Personal NFS Garage & Car Tuning Showcase
# ---------------------------------------------------------------------------


def _serialize_garage_payload(request, customer, car, tab="", cars=None):
    state = garage_state(customer, car, tab=tab)
    project = state["project"]
    showcase = state["showcase"]

    slots = [
        {
            "slot": s.slot,
            "label": s.label,
            "category_id": s.category.pk,
            "category_slug": s.category.slug,
            "category_name": s.category.name,
            "count": s.count,
            "state": s.state,
            "x": s.x,
            "y": s.y,
        }
        for s in state["slots"]
    ]
    menu = [
        {
            "category": serialize_category(cat, count=n),
            "state": st,
        }
        for cat, n, st in state["menu"]
    ]
    project_lines = [
        {
            "item_id": ln["item"].pk,
            "qty": ln["item"].qty,
            "max_qty": ln["max_qty"],
            "total": ln["total"],
            "total_formatted": format_rub(ln["total"]) if ln["total"] is not None else "По запросу",
            "old_total": ln.get("old_total"),
            "old_total_formatted": format_rub(ln["old_total"]) if ln.get("old_total") else None,
            "product": serialize_product(request, ln["product"], compat=ln["compat"], in_project=True),
        }
        for ln in project.lines
    ]
    missing = [
        {
            "for_product": d.product.name,
            "reason": d.reason,
            "qty": d.qty,
            "product": serialize_product(request, d.depends_on),
        }
        for d in project.missing
    ]
    shelf = [
        serialize_product(
            request, p, compat=getattr(p, "compat", None),
            in_project=getattr(p, "in_project", False), ordered=getattr(p, "ordered", False)
        )
        for p in state["shelf"]
    ]
    hist = [
        {
            "id": f"{row.kind}-{row.entry.pk}" if row.entry else f"order-{idx}-{row.title}",
            "entry_id": row.entry.pk if row.entry else None,
            "date": row.date.isoformat(),
            "title": row.title,
            "sub": row.sub,
            "kind": row.kind,
            "status": row.status,
        }
        for idx, row in enumerate(state["history"])
    ]
    if cars is None:
        cars = list(customer.cars.select_related("version__body__model__brand").all())
    return {
        "is_guest": False,
        "cars": [serialize_garage_car(request, c) for c in cars],
        "car": serialize_garage_car(request, car),
        "showcase": {
            "total": showcase.total,
            "parts": showcase.parts,
            "bodykit": showcase.bodykit,
            "in_stock": showcase.in_stock,
            "sale": showcase.sale,
        },
        "tune": state["tune"],
        "groups": state["groups"],
        "slots": slots,
        "menu": menu,
        "tab": state["tab"],
        "active_slot": state["active_slot"],
        "shelf": shelf,
        "project": {
            "qty": project.qty,
            "total": project.total,
            "total_formatted": format_rub(project.total),
            "subtotal": project.subtotal,
            "discount": project.discount,
            "discount_formatted": format_rub(project.discount) if project.discount > 0 else None,
            "priced": project.priced,
            "eta_days": project.eta_days,
            "all_in_stock": project.all_in_stock,
            "lines": project_lines,
            "missing": missing,
        },
        "ordered_qty": state["ordered_qty"],
        "ordered_total": state["ordered_total"],
        "ordered_total_formatted": format_rub(state["ordered_total"]),
        "history": hist,
        "mileage": state["mileage"],
        "open_lead": serialize_lead(state["open_lead"]) if state["open_lead"] else None,
    }


@api_view(["GET"])
def garage_home(request):
    """Главный экран / Гараж: работает и для вошедшего клиента, и для гостя с выбранной version_id."""
    customer = get_api_customer(request)
    tab = (request.GET.get("tab") or "").strip()

    if customer is not None:
        cars = list(customer.cars.select_related("version__body__model__brand").all())
        car_id = request.GET.get("car_id")
        active = None
        if car_id:
            try:
                cid = int(car_id)
                active = next((c for c in cars if c.pk == cid), None)
            except ValueError:
                pass
        if active is None and cars:
            active = cars[0]

        if active is not None:
            payload = _serialize_garage_payload(request, customer, active, tab=tab, cars=cars)
            return JsonResponse(payload)

    # Гость или пустой гараж: показываем выбранную или самую популярную машину с реальными товарами
    version_id = request.GET.get("version_id")
    selection = _selection_from_version(version_id)
    if selection is None:
        pop = popular_models(per_brand=1, brands=3)["cards"]
        if pop:
            v = pop[0]
            selection = CarSelection(v.body.model.brand, v.body.model, v.body, v)
    if selection is None:
        return JsonResponse({"cars": [], "car": None, "is_guest": customer is None})

    showcase = car_showcase(selection, limit=18)
    base = filter_by_car(storefront_products(), selection).prefetch_related("compatibility")
    active_category = next((c for c, _, _ in showcase.categories if c.slug == tab), None)
    if active_category:
        base = base.filter(category=active_category)
    elif tab == "sale":
        base = base.filter(active_sale_q())
    shelf = [serialize_product(request, p, compat=compat_for(p, selection)) for p in list(base[:24])]
    slots = []
    seen = set()
    spots = selection.version.photo_spots or {}
    for cat, n, _ in showcase.categories:
        if not cat.slot or cat.slot in seen:
            continue
        seen.add(cat.slot)
        x, y = spots.get(cat.slot) or (None, None)
        slots.append({
            "slot": cat.slot,
            "label": cat.name,
            "category_id": cat.pk,
            "category_slug": cat.slug,
            "category_name": cat.name,
            "count": n,
            "state": "free",
            "x": x,
            "y": y,
        })
    return JsonResponse({
        "is_guest": customer is None,
        "cars": [],
        "guest_version": serialize_version(request, selection.version),
        "showcase": {
            "total": showcase.total, "parts": showcase.parts, "bodykit": showcase.bodykit,
            "in_stock": showcase.in_stock, "sale": showcase.sale,
        },
        "tune": {"done": 0, "of": len(slots), "pct": 0},
        "groups": [],
        "slots": slots,
        "menu": [{"category": serialize_category(c, count=n), "state": "free"} for c, n, _ in showcase.categories],
        "tab": tab,
        "shelf": shelf,
        "project": {"qty": 0, "total": 0, "total_formatted": "0\u00a0₽", "subtotal": 0, "discount": 0,
                    "discount_formatted": None, "priced": True, "eta_days": None, "all_in_stock": True,
                    "lines": [], "missing": []},
        "history": [],
    })


@api_view(["POST"], require_auth=True)
def garage_car_create(request):
    customer = get_api_customer(request)
    data = parse_json(request)
    version = selectable_versions().select_related("body__model__brand").filter(pk=data.get("version_id")).first()
    if version is None:
        return JsonResponse({"error": "Выберите версию кузова из справочника"}, status=400)
    is_primary = bool(data.get("is_primary", not customer.cars.exists()))
    if is_primary:
        customer.cars.update(is_primary=False)
    year = data.get("year")
    try:
        year = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    if year is not None and year < 0:
        return JsonResponse({"error": "Некорректный год выпуска"}, status=400)
    car = GarageCar.objects.create(
        customer=customer,
        version=version,
        name=(data.get("name") or "").strip()[:60],
        year=year,
        vin=(data.get("vin") or "").strip().upper()[:17],
        is_primary=is_primary,
        notify=bool(data.get("notify", True)),
    )
    GarageTuningPreset.objects.get_or_create(car=car)
    return JsonResponse({"car": serialize_garage_car(request, car)}, status=201)


@api_view(["PATCH", "DELETE"], require_auth=True)
def garage_car_detail(request, pk):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    if request.method == "DELETE":
        was_primary = car.is_primary
        car.delete()
        if was_primary:
            nxt = customer.cars.first()
            if nxt:
                nxt.is_primary = True
                nxt.save(update_fields=["is_primary"])
        return JsonResponse({"ok": True})

    data = parse_json(request)
    if "name" in data:
        car.name = str(data["name"] or "").strip()[:60]
    if "vin" in data:
        car.vin = str(data["vin"] or "").strip().upper()[:17]
    if "year" in data:
        year = int(data["year"]) if data["year"] not in (None, "") else None
        if year is not None and year < 0:
            return JsonResponse({"error": "Некорректный год выпуска"}, status=400)
        car.year = year
    if "notify" in data:
        car.notify = bool(data["notify"])
    if data.get("is_primary"):
        customer.cars.exclude(pk=car.pk).update(is_primary=False)
        car.is_primary = True
    car.save()
    return JsonResponse({"car": serialize_garage_car(request, car)})


@api_view(["PATCH"], require_auth=True)
def garage_car_tuning(request, pk):
    """Сохраняет 3D-пресет NFS-тюнинга машины на сервере."""
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    preset, _ = GarageTuningPreset.objects.get_or_create(car=car)
    data = parse_json(request)

    str_limits = {
        "paint_hex": 16,
        "rim_color_hex": 16,
        "caliper_color_hex": 16,
        "underglow_hex": 16,
        "headlight_hex": 16,
        "music_station": 40,
    }
    for f, maxlen in str_limits.items():
        if f in data and isinstance(data[f], str):
            setattr(preset, f, data[f][:maxlen])
    choice_fields = {
        "finish": GarageTuningPreset.Finish.values,
        "rim_style": GarageTuningPreset.RimStyle.values,
        "spoiler_style": GarageTuningPreset.SpoilerStyle.values,
        "bodykit_style": GarageTuningPreset.BodykitStyle.values,
    }
    for f, valid in choice_fields.items():
        if data.get(f) in valid:
            setattr(preset, f, data[f])
    for bf in ("underglow_enabled", "carbon_hood"):
        if bf in data:
            setattr(preset, bf, bool(data[bf]))
    if "stance_drop" in data:
        preset.stance_drop = max(0.0, min(1.0, float(data["stance_drop"])))
    if "camber_deg" in data:
        preset.camber_deg = max(0.0, min(8.0, float(data["camber_deg"])))
    if "tint_level" in data:
        preset.tint_level = max(0.0, min(1.0, float(data["tint_level"])))
    preset.save()
    return JsonResponse({"tuning_preset": serialize_tuning_preset(car)})


@api_view(["POST"], require_auth=True)
def garage_project_toggle(request, pk, product_id):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    product = get_object_or_404(Product, pk=product_id)
    data = parse_json(request)
    action = data.get("action", "toggle")

    item = ProjectItem.objects.filter(car=car, product=product).first()
    if action == "remove" or (action == "toggle" and item is not None):
        if item:
            item.delete()
        in_project = False
    else:
        if not fits(car, product):
            return JsonResponse({"error": "Эта деталь не подходит выбранной машине"}, status=400)
        qty = max(1, min(99, int(data.get("qty") or 1)))
        if item:
            item.qty = qty
            item.save(update_fields=["qty"])
        else:
            ProjectItem.objects.create(car=car, product=product, qty=qty)
        in_project = True

    return JsonResponse({
        "in_project": in_project,
        "garage": _serialize_garage_payload(request, customer, car),
    })


@api_view(["POST"], require_auth=True)
def garage_project_to_cart(request, pk):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    ordered = ordered_items(customer, car)
    project = build_project(car, {i.product_id for i in ordered if i.product_id})
    cart = _customer_cart(customer, create=True)
    added_count = 0
    skipped = []
    for pitem in project.items:
        product = pitem.product
        limit = cart_service.qty_limit(product)
        if not product.has_price or limit <= 0:
            skipped.append(product.name)
            continue
        citem = CartItem.objects.filter(cart=cart, product=product, version=car.version).first()
        already = citem.qty if citem else 0
        add_qty = max(min(pitem.qty, limit - already), 0)
        if citem is None and add_qty > 0:
            CartItem.objects.create(
                cart=cart, product=product, version=car.version, qty=add_qty, price_seen=product.current_price()
            )
            added_count += add_qty
        elif citem and add_qty > 0:
            citem.qty += add_qty
            citem.price_seen = product.current_price()
            citem.save()
            added_count += add_qty
    cart.save()
    return JsonResponse({
        "added_qty": added_count,
        "skipped": skipped,
        "cart_count": sum(cart.items.values_list("qty", flat=True)),
    })


@api_view(["POST"], require_auth=True)
def garage_project_send(request, pk):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    data = parse_json(request)
    raw_phone = (data.get("phone") or customer.phone or "").strip()
    phone = normalize_phone(raw_phone)
    if not phone:
        return JsonResponse({"error": "Укажите корректный телефон для связи с менеджером"}, status=400)
    lead, created = project_lead(
        car,
        phone=phone,
        install=bool(data.get("install", False)),
        comment=(data.get("comment") or "").strip()[:1000],
        actor=request.user,
    )
    return JsonResponse({"lead": serialize_lead(lead), "created": created}, status=201 if created else 200)


@api_view(["POST"], require_auth=True)
def garage_log_add(request, pk):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    data = parse_json(request)
    title = (data.get("title") or "").strip()[:120]
    if not title:
        return JsonResponse({"error": "Укажите, что было сделано"}, status=400)
    raw_date = data.get("date")
    try:
        entry_date = date.fromisoformat(raw_date) if raw_date else timezone.localdate()
    except ValueError:
        entry_date = timezone.localdate()
    mileage = data.get("mileage")
    try:
        mileage = int(mileage) if mileage not in (None, "") else None
    except (TypeError, ValueError):
        mileage = None
    if mileage is not None and mileage < 0:
        return JsonResponse({"error": "Некорректный пробег"}, status=400)
    entry = CarLogEntry.objects.create(
        car=car, date=entry_date, title=title, mileage=mileage, note=(data.get("note") or "").strip()[:500]
    )
    return JsonResponse({"id": entry.pk, "garage": _serialize_garage_payload(request, customer, car)}, status=201)


@api_view(["DELETE"], require_auth=True)
def garage_log_delete(request, pk, entry_id):
    customer = get_api_customer(request)
    car = get_object_or_404(GarageCar, pk=pk, customer=customer)
    entry = get_object_or_404(CarLogEntry, pk=entry_id, car=car)
    entry.delete()
    return JsonResponse({"ok": True})


# ---------------------------------------------------------------------------
# Catalog & Products
# ---------------------------------------------------------------------------


@api_view(["GET"])
def categories_list(request):
    version_id = request.GET.get("version_id")
    selection = _selection_from_version(version_id)
    base = storefront_products()
    # Счётчики учитывают те же фильтры, что и выдача каталога: акции и наличие.
    if (request.GET.get("section") or "").strip() == "sale":
        base = base.filter(active_sale_q())
    mode = (request.GET.get("mode") or "").strip()
    if mode in (SaleMode.IN_STOCK, SaleMode.ON_ORDER):
        base = base.filter(sale_mode=mode)
    if selection:
        base = filter_by_car(base, selection)
    counts = {}
    for cid in base.values_list("category_id", flat=True):
        counts[cid] = counts.get(cid, 0) + 1
    cats = [
        serialize_category(c, count=counts.get(c.pk, 0))
        for c in Category.objects.filter(is_active=True).order_by("section", "sort", "name")
    ]
    return JsonResponse({"categories": cats})


@api_view(["GET"])
def catalog_list(request):
    customer = get_api_customer(request)
    qs = storefront_products().prefetch_related("compatibility", "sale_entries")
    section = (request.GET.get("section") or "").strip()
    category_slug = (request.GET.get("category") or "").strip()
    slot = (request.GET.get("slot") or "").strip()
    mode = (request.GET.get("mode") or "").strip()
    q = (request.GET.get("q") or "").strip()
    sort = (request.GET.get("sort") or "").strip()
    version_id = request.GET.get("version_id")
    car_id = request.GET.get("car_id")

    selection = _selection_from_version(version_id)
    project_ids = set()
    ordered_ids = set()
    if customer:
        car = None
        if car_id:
            car = customer.cars.select_related("version__body__model__brand").filter(pk=car_id).first()
            if car and selection is None:
                selection = selection_for(car)
        elif selection is not None:
            car = customer.cars.select_related("version__body__model__brand").filter(version=selection.version).first()
        else:
            car = customer.primary_car
        if car:
            project_ids = set(car.project.values_list("product_id", flat=True))
            ordered_ids = {i.product_id for i in ordered_items(customer, car) if i.product_id}

    if section == "sale":
        qs = qs.filter(active_sale_q())
    elif section in (Section.PARTS, Section.BODYKIT):
        qs = qs.filter(section=section)
        if section == Section.BODYKIT:
            qs = qs.filter(sale_mode=SaleMode.ON_ORDER)
    if category_slug:
        qs = qs.filter(category__slug=category_slug)
    if slot:
        qs = qs.filter(category__slot=slot)
    if mode in (SaleMode.IN_STOCK, SaleMode.ON_ORDER):
        qs = qs.filter(sale_mode=mode)
    if selection:
        qs = filter_by_car(qs, selection)
    if q:
        qs = search(qs, q)

    if sort == "price_asc":
        qs = with_current_price(qs).order_by("effective_price", "-id")
    elif sort == "price_desc":
        qs = with_current_price(qs).order_by("-effective_price", "-id")

    try:
        page = max(1, int(request.GET.get("page") or 1))
        per_page = min(60, max(1, int(request.GET.get("limit") or 30)))
    except ValueError:
        page, per_page = 1, 30
    total = qs.count()
    items = list(qs[(page - 1) * per_page : page * per_page])
    return JsonResponse({
        "total": total,
        "page": page,
        "has_more": page * per_page < total,
        "products": [
            serialize_product(
                request, p,
                compat=compat_for(p, selection) if selection else None,
                in_project=p.pk in project_ids,
                ordered=p.pk in ordered_ids,
            )
            for p in items
        ],
    })


@api_view(["GET"])
def product_detail(request, slug):
    customer = get_api_customer(request)
    product = get_object_or_404(
        storefront_products().prefetch_related("compatibility__version__body__model__brand", "sale_entries"),
        slug=slug,
    )
    version_id = request.GET.get("version_id")
    selection = _selection_from_version(version_id)
    in_project = False
    ordered = False
    if customer:
        car = customer.primary_car
        if car:
            if selection is None:
                selection = selection_for(car)
            in_project = ProjectItem.objects.filter(car=car, product=product).exists()
            ordered = any(i.product_id == product.pk for i in ordered_items(customer, car))
    return JsonResponse({
        "product": serialize_product(
            request, product,
            compat=compat_for(product, selection) if selection else None,
            in_project=in_project,
            ordered=ordered,
            detailed=True,
        )
    })


# ---------------------------------------------------------------------------
# Cart, Checkout & Orders
# ---------------------------------------------------------------------------


def _serialize_cart(request, customer, city=None, method=None):
    cart = _customer_cart(customer)
    loyalty = loyalty_state(customer)
    city = city or (customer.city if customer else City.objects.filter(is_active=True).first())
    summary = cart_service.summarize(cart, loyalty.percent, city=city, method=method)
    lines = [{
        "id": ln.item.pk, "qty": ln.qty, "max_qty": ln.max_qty,
        "unit_price": ln.priced.unit_price,
        "unit_price_formatted": format_rub(ln.priced.unit_price) if ln.priced.unit_price is not None else "По запросу",
        "total": ln.total, "total_formatted": format_rub(ln.total),
        "old_total": ln.old_total,
        "old_total_formatted": format_rub(ln.old_total) if ln.old_total else None,
        "warnings": ln.warnings, "blockers": ln.blockers, "price_changed": ln.price_changed,
        "version_name": ln.item.version.full_name if ln.item.version_id else None,
        "product": serialize_product(request, ln.product, compat=ln.compat),
    } for ln in summary.lines]
    quote = None
    if summary.quote:
        q = summary.quote
        quote = {
            "method": q.method,
            "method_label": q.method_label,
            "cost": q.cost,
            "cost_formatted": format_rub(q.cost) if q.cost is not None else "Рассчитает менеджер",
            "is_final": q.is_final,
            "payer": q.payer,
            "payer_label": q.payer_label,
            "carrier": q.carrier,
            "note": q.note,
        }
    return {
        "items_count": summary.items_count,
        "items_subtotal": summary.items_subtotal,
        "items_subtotal_formatted": format_rub(summary.items_subtotal),
        "discount_total": summary.discount_total,
        "discount_total_formatted": format_rub(summary.discount_total),
        "items_total": summary.items_total,
        "items_total_formatted": format_rub(summary.items_total),
        "payable_now": summary.payable_now,
        "payable_now_formatted": format_rub(summary.payable_now),
        "has_blockers": summary.has_blockers,
        "has_price_changes": bool(summary.price_changes),
        "loyalty_percent": float(summary.loyalty_percent),
        "city": serialize_city(city),
        "available_methods": available_methods(city),
        "quote": quote,
        "lines": lines,
    }


@api_view(["GET"], require_auth=True)
def cart_view(request):
    customer = get_api_customer(request)
    city_id = request.GET.get("city_id")
    city = City.objects.filter(pk=city_id, is_active=True).first() if city_id else customer.city
    method = request.GET.get("method") or None
    return JsonResponse(_serialize_cart(request, customer, city=city, method=method))


@api_view(["POST"], require_auth=True)
def cart_add(request):
    customer = get_api_customer(request)
    data = parse_json(request)
    product = get_object_or_404(Product.objects.published(), pk=data.get("product_id"))
    qty = max(1, min(99, int(data.get("qty") or 1)))
    version = None
    if data.get("version_id"):
        version = selectable_versions().filter(pk=int(data["version_id"])).first()
    elif customer.primary_car:
        version = customer.primary_car.version

    if not product.has_price:
        return JsonResponse({"error": "Цена по запросу — оформите заявку на подбор"}, status=400)
    limit = cart_service.qty_limit(product)
    if limit <= 0:
        return JsonResponse({"error": "Товар временно закончился на складе"}, status=400)
    cart = _customer_cart(customer, create=True)
    item = CartItem.objects.filter(cart=cart, product=product, version=version).first()
    already = item.qty if item else 0
    added = max(min(qty, limit - already), 0)
    if item is None:
        if added <= 0:
            return JsonResponse({"error": f"Доступно не более {limit} шт."}, status=400)
        CartItem.objects.create(cart=cart, product=product, version=version, qty=added, price_seen=product.current_price())
    elif added > 0:
        item.qty += added
        item.price_seen = product.current_price()
        item.save()
    cart.save()
    return JsonResponse({"added": added, "cart": _serialize_cart(request, customer)})


@api_view(["PATCH", "DELETE"], require_auth=True)
def cart_item_detail(request, item_id):
    customer = get_api_customer(request)
    cart = _customer_cart(customer)
    if cart is None:
        return JsonResponse({"error": "Корзина пуста"}, status=404)
    item = get_object_or_404(CartItem, pk=item_id, cart=cart)
    city = None
    if request.GET.get("city_id"):
        city = City.objects.filter(pk=request.GET["city_id"], is_active=True).first()
    method = request.GET.get("delivery_method") or None
    if request.method == "DELETE":
        item.delete()
        return JsonResponse({"cart": _serialize_cart(request, customer, city=city, method=method)})
    data = parse_json(request)
    qty = int(data.get("qty") or 0)
    if qty <= 0:
        item.delete()
    else:
        limit = cart_service.qty_limit(item.product)
        if limit <= 0:
            return JsonResponse({"error": "Товар временно закончился на складе"}, status=400)
        item.qty = min(qty, limit)
        item.price_seen = item.product.current_price()
        item.save()
    return JsonResponse({"cart": _serialize_cart(request, customer, city=city, method=method)})


@api_view(["POST"], require_auth=True)
def checkout_create(request):
    customer = get_api_customer(request)
    cart = _customer_cart(customer)
    data = parse_json(request)
    name = (data.get("name") or customer.name or "").strip()[:120]
    phone = normalize_phone(data.get("phone") or customer.phone or "")
    email = (data.get("email") or customer.email or "").strip()
    city = City.objects.filter(pk=data.get("city_id"), is_active=True).first() or customer.city
    method = data.get("delivery_method") or DeliveryMethod.PICKUP
    if method not in DeliveryMethod.values:
        method = DeliveryMethod.PICKUP
    allowed_methods = available_methods(city) if city else list(DeliveryMethod.values)
    if allowed_methods and method not in allowed_methods:
        return JsonResponse({"error": "Выбранный способ доставки недоступен для этого города"}, status=400)
    address = (data.get("address") or "").strip()[:255]
    if method == DeliveryMethod.COURIER and not address:
        return JsonResponse({"error": "Укажите адрес доставки"}, status=400)
    if not name or not phone:
        return JsonResponse({"error": "Укажите имя и корректный телефон"}, status=400)
    if data.get("pd_consent") is not True:
        return JsonResponse({"error": CONSENT_ERROR, "code": "pd_consent_required"}, status=400)
    if throttled(request, "checkout", 10, 600):
        return too_many()

    loyalty = loyalty_state(customer)
    summary = cart_service.summarize(cart, loyalty.percent, city=city, method=method)
    if summary.price_changes and data.get("accept_prices", True):
        cart_service.accept_price_changes(cart)
        summary = cart_service.summarize(cart, loyalty.percent, city=city, method=method)

    version = None
    if data.get("version_id"):
        version = selectable_versions().filter(pk=data["version_id"]).first()
    elif customer.primary_car:
        version = customer.primary_car.version

    raw_idem = request.META.get("HTTP_X_IDEMPOTENCY_KEY") or data.get("idempotency_key") or ""
    idem = str(raw_idem).strip()[:64] or secrets.token_hex(16)
    try:
        order, created = order_service.create_order(
            request,
            {
                "name": name,
                "phone": phone,
                "email": email,
                "comment": (data.get("comment") or "").strip()[:1000],
                "city": city,
                "delivery_method": method,
                "address": address,
                "recipient": (data.get("recipient") or name).strip()[:120],
                "version": version,
                "accept_prices": bool(data.get("accept_prices", True)),
            },
            summary,
            idem,
        )
    except order_service.OrderError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    if created:
        record_consent(request, order, "order")
    if created and cart:
        cart.items.all().delete()
    return JsonResponse({"order": serialize_order(request, order, detailed=True), "created": created}, status=201)


@api_view(["GET"], require_auth=True)
def orders_list(request):
    customer = get_api_customer(request)
    qs = customer.orders.prefetch_related("items").order_by("-created")[:40]
    return JsonResponse({"orders": [serialize_order(request, o) for o in qs]})


@api_view(["GET"], require_auth=True)
def order_detail(request, number):
    customer = get_api_customer(request)
    order = get_object_or_404(Order.objects.prefetch_related("items__product__images"), number=number, customer=customer)
    return JsonResponse({"order": serialize_order(request, order, detailed=True)})


@api_view(["POST"], require_auth=True)
def order_pay(request, number):
    customer = get_api_customer(request)
    order = get_object_or_404(Order, number=number, customer=customer)
    try:
        return_url = request.build_absolute_uri(order.get_absolute_url() + "&payment=return")
        pay_path = payment_service.start_payment(order, return_url)
    except payment_service.PaymentError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"payment_url": request.build_absolute_uri(pay_path)})


# ---------------------------------------------------------------------------
# Leads / Requests (Заявки)
# ---------------------------------------------------------------------------


@api_view(["GET", "POST"])
def leads_endpoint(request):
    customer = get_api_customer(request)
    if request.method == "GET":
        if customer is None:
            return JsonResponse({"leads": []})
        qs = Lead.objects.filter(customer=customer).select_related("version__body__model__brand", "product")[:40]
        return JsonResponse({"leads": [serialize_lead(lead) for lead in qs]})

    data = parse_json(request)
    kind = data.get("kind") if data.get("kind") in Lead.Kind.values else Lead.Kind.SELECTION
    name = (data.get("name") or (customer.name if customer else "")).strip()[:120]
    phone = normalize_phone(data.get("phone") or (customer.phone if customer else ""))
    task = (data.get("task") or "").strip()[:2000]
    if not name or not phone or not task:
        return JsonResponse({"error": "Заполните имя, телефон и описание задачи"}, status=400)
    if data.get("pd_consent") is not True:
        return JsonResponse({"error": CONSENT_ERROR, "code": "pd_consent_required"}, status=400)
    if throttled(request, "lead", 5, 600):
        return too_many()

    city = City.objects.filter(pk=data.get("city_id"), is_active=True).first() or (customer.city if customer else None)
    version = selectable_versions().filter(pk=int(data["version_id"])).first() if data.get("version_id") else None
    garage_car = None
    if customer and data.get("garage_car_id"):
        garage_car = customer.cars.filter(pk=data["garage_car_id"]).first()
        if garage_car and not version:
            version = garage_car.version
    elif customer and not version and customer.primary_car:
        garage_car = customer.primary_car
        version = garage_car.version

    sku = (data.get("sku") or "").strip()[:64]
    product = Product.objects.filter(sku=sku).first() if sku else None
    lead = Lead.objects.create(
        kind=kind,
        customer=customer,
        name=name,
        phone=phone,
        email=(data.get("email") or (customer.email if customer else "")).strip(),
        city=city,
        version=version,
        car_text=(data.get("car_text") or (version.full_name if version else "")).strip()[:200],
        garage_car=garage_car,
        task=task,
        desired_date=(data.get("desired_date") or "").strip()[:100],
        product=product,
        sku=sku,
        source_url="iOS App APEX",
    )
    record_consent(request, lead, "lead")
    telegram.notify_lead(lead)
    queue_email(lead.email, f"Заявка #{lead.pk} принята", "Мы получили вашу заявку из iOS-приложения и скоро свяжемся.",
                related=f"lead:{lead.pk}")
    if customer:
        Notification.objects.create(
            customer=customer,
            kind=Notification.Kind.ORDER,
            event_key=f"lead:{lead.pk}",
            title=f"Заявка #{lead.pk} принята ({lead.get_kind_display()})",
            body=f"{lead.car_display or 'Авто'} · {ShopSettings.get().response_promise}",
            channel="ios",
        )
        queue_push(
            customer,
            title=f"Заявка #{lead.pk} принята",
            body=f"{lead.get_kind_display()} — менеджер уже получил обращение",
            data={"type": "lead", "lead_id": lead.pk},
            related=f"lead:{lead.pk}",
        )
    return JsonResponse({"lead": serialize_lead(lead)}, status=201)


@api_view(["POST"])
def partner_apply(request):
    customer = get_api_customer(request)
    data = parse_json(request)
    name = (data.get("name") or (customer.name if customer else "")).strip()[:120]
    phone = normalize_phone(data.get("phone") or (customer.phone if customer else ""))
    company = (data.get("company") or "").strip()[:160]
    city = (data.get("city") or (customer.city.name if customer and customer.city else "")).strip()[:100]
    btype = data.get("business_type")
    if btype not in PartnerApplication.BusinessType.values:
        btype = PartnerApplication.BusinessType.STUDIO
    if not name or not phone or not company or not city:
        return JsonResponse({"error": "Укажите имя, телефон, город и название компании"}, status=400)
    if data.get("pd_consent") is not True:
        return JsonResponse({"error": CONSENT_ERROR, "code": "pd_consent_required"}, status=400)
    if throttled(request, "partner", 5, 600):
        return too_many()
    app = PartnerApplication.objects.create(
        name=name, phone=phone, email=(data.get("email") or "").strip(), city=city, company=company,
        business_type=btype, comment=(data.get("comment") or "").strip()[:1000], customer=customer,
    )
    record_consent(request, app, "partner")
    telegram.notify_partner(app)
    return JsonResponse({"id": app.pk, "status": app.status}, status=201)


# ---------------------------------------------------------------------------
# Push Notifications & Notification Center
# ---------------------------------------------------------------------------


@api_view(["POST"])
def push_register(request):
    customer = get_api_customer(request)
    data = parse_json(request)
    token = (data.get("token") or "").strip()[:255]
    if not token:
        return JsonResponse({"error": "Отсутствует APNs token"}, status=400)
    if throttled(request, "push-register", 30, 600):
        return too_many()
    existing = PushDevice.objects.filter(token=token).first()
    if existing and existing.customer_id and customer is None:
        # Без входа нельзя перепривязать устройство, уже закреплённое за клиентом, и отключить его уведомления.
        return JsonResponse({"id": existing.pk, "registered": True})
    device, _ = PushDevice.objects.update_or_create(
        token=token,
        defaults={
            "customer": customer,
            "user": request.user if getattr(request.user, "is_authenticated", False) else None,
            "platform": (data.get("platform") or "ios")[:20],
            "bundle_id": (data.get("bundle_id") or settings.APNS_BUNDLE_ID)[:120],
            "sandbox": bool(data.get("sandbox", True)),
            "app_version": (data.get("app_version") or "")[:40],
            "is_active": True,
        },
    )
    return JsonResponse({"id": device.pk, "registered": True})


@api_view(["POST"])
def push_unregister(request):
    data = parse_json(request)
    token = (data.get("token") or "").strip()
    if token:
        # Отключить можно своё устройство или ничьё; чужое — нет.
        customer = get_api_customer(request)
        owned = Q(customer__isnull=True) | (Q(customer=customer) if customer else Q(pk__in=[]))
        PushDevice.objects.filter(owned, token=token).update(is_active=False)
    return JsonResponse({"ok": True})


@api_view(["POST"], require_auth=True)
def push_test(request):
    """Создаёт реальное уведомление в центре уведомлений и отправляет push-событие в Outbox."""
    customer = get_api_customer(request)
    car = customer.primary_car
    car_name = car.title if car else "вашего автомобиля"
    notif = Notification.objects.create(
        customer=customer,
        kind=Notification.Kind.SALE,
        event_key=f"ios-test:{secrets.token_hex(6)}",
        title=f"APEX Гараж · Новые детали для {car_name}",
        body="Push-уведомления успешно подключены к серверу APEX. Вы первым узнаете о скидках, поступлениях и статусах заказов.",
        cars=car_name,
        channel="push",
    )
    queued = queue_push(customer, notif.title, notif.body, data={"type": "notification", "notification_id": notif.pk},
                        related=f"notif:{notif.pk}")
    return JsonResponse({
        "notification": serialize_notification(notif),
        "queued_devices": queued,
    })


@api_view(["GET"], require_auth=True)
def notifications_list(request):
    customer = get_api_customer(request)
    qs = customer.notifications.select_related("product", "order")[:50]
    unread = customer.notifications.filter(read_at__isnull=True).count()
    return JsonResponse({
        "unread_count": unread,
        "notifications": [serialize_notification(n) for n in qs],
    })


@api_view(["POST"], require_auth=True)
def notification_read(request, pk):
    customer = get_api_customer(request)
    notif = get_object_or_404(Notification, pk=pk, customer=customer)
    if notif.read_at is None:
        notif.read_at = timezone.now()
        notif.save(update_fields=["read_at"])
    return JsonResponse({"notification": serialize_notification(notif)})


@api_view(["POST"], require_auth=True)
def notifications_read_all(request):
    customer = get_api_customer(request)
    customer.notifications.filter(read_at__isnull=True).update(read_at=timezone.now())
    return JsonResponse({"ok": True})
