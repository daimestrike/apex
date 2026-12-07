from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.signals import user_logged_in
from django.contrib.auth.views import LoginView
from django.core import signing
from django.db import transaction
from django.dispatch import receiver
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from cars import selection as car_selection
from cars.models import selectable_versions
from catalog.models import Product
from core.consent import record_consent
from core.models import City
from core.models import DeliveryMethod
from core.services import current_city, queue_email, quote_delivery, rate_limited, track
from customers.forms import (AddressForm, CarLogForm, GarageCarForm, LoginForm, ProfileForm, ProjectSendForm,
                             RegisterForm, SubscriptionForm)
from customers import garage as garage_service
from customers.models import Address, CarLogEntry, Customer, GarageCar, LoyaltyEntry, Notification, ProjectItem
from customers.services import get_customer, loyalty_state, notification_link
from core.templatetags.apex import plural
from orders.cart import add_item as add_to_cart, qty_limit
from orders.models import Order
from orders.payments import online_enabled
from orders.views import _default_method

EMAIL_SALT = "apex-email-confirm"


def _customer_or_create(request):
    customer = get_customer(request)
    if customer is None:
        user = request.user
        customer = Customer.objects.create(user=user, name=user.get_full_name() or user.username, email=user.email)
    return customer


def customer_required(view):
    @login_required
    def wrapper(request, *args, **kwargs):
        request.customer = _customer_or_create(request)
        return view(request, *args, **kwargs)

    wrapper.__name__ = view.__name__
    return wrapper


@receiver(user_logged_in)
def _resolve_city_on_login(sender, request, user, **kwargs):
    """Разницу между городом сессии и профиля клиент разрешает явно (FR08)."""
    customer = Customer.objects.filter(user=user).first()
    if not customer:
        return
    _attach_cart_on_login(request, customer)
    session_city = request.session.get("city_id")
    if not session_city:
        return
    if customer.city_id is None:
        customer.city_id = session_city
        customer.save(update_fields=["city"])
    elif customer.city_id != session_city:
        request.session["city_conflict"] = {
            "session": City.objects.filter(pk=session_city).values_list("name", flat=True).first(),
            "session_id": session_city,
            "profile": customer.city.name,
            "profile_id": customer.city_id,
        }


def _attach_cart_on_login(request, customer):
    """Корзина из этого браузера переходит к аккаунту; если в браузере корзины нет — возвращаем сохранённую.

    Раньше корзина привязывалась, только если в сессии был выбран город, и не восстанавливалась после выхода
    или на другом устройстве."""
    from orders.models import Cart

    cart_id = request.session.get("cart_id")
    cart = Cart.objects.filter(pk=cart_id, items__isnull=False).first() if cart_id else None
    if cart and cart.customer_id in (None, customer.pk):
        Cart.objects.filter(pk=cart.pk).update(customer=customer)
        return
    saved = Cart.objects.filter(customer=customer, items__isnull=False).order_by("-updated").first()
    if saved:
        request.session["cart_id"] = saved.pk
    elif cart_id:
        # Чужая корзина в сессии: не отдаём её новому аккаунту.
        request.session.pop("cart_id", None)


class ApexLoginView(LoginView):
    template_name = "customers/login.html"
    authentication_form = LoginForm

    def get_success_url(self):
        url = self.get_redirect_url()
        if url:
            return url
        customer = Customer.objects.filter(user=self.request.user).first()
        # При входе сразу показываем гараж и подходящие товары (требование 7).
        if customer and customer.cars.exists():
            return reverse("garage")
        return reverse("account")


def register(request):
    form = RegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        with transaction.atomic():
            user = get_user_model().objects.create_user(
                username=data["email"], email=data["email"], password=data["password1"], first_name=data["name"]
            )
            city = data.get("city")
            if city is None and request.session.get("city_id"):
                city = City.objects.filter(pk=request.session["city_id"]).first()
            customer = Customer.objects.create(
                user=user, name=data["name"], email=data["email"], phone=data.get("phone") or "", city=city
            )
            record_consent(request, customer, "register")
        _send_confirmation(request, customer)
        login(request, user, backend="customers.auth.EmailBackend")
        messages.success(request, "Аккаунт создан. Подтвердите email по ссылке из письма.")
        return redirect("garage_add")
    return render(request, "customers/register.html", {"form": form})


def queue_email_confirmation(request, customer):
    """Письмо со ссылкой подтверждения email. Используется сайтом и мобильным API."""
    token = signing.dumps({"c": customer.pk, "e": customer.email}, salt=EMAIL_SALT)
    link = request.build_absolute_uri(reverse("confirm_email", args=[token]))
    queue_email(customer.email, "Подтвердите email в APEX", f"Подтвердите адрес по ссылке: {link}",
                related=f"customer:{customer.pk}")
    return link


def _send_confirmation(request, customer):
    link = queue_email_confirmation(request, customer)
    from django.conf import settings

    if settings.DEBUG:
        messages.info(request, f"Режим разработки — ссылка подтверждения: {link}")


def confirm_email(request, token):
    try:
        data = signing.loads(token, salt=EMAIL_SALT, max_age=60 * 60 * 24 * 3)
    except signing.BadSignature:
        messages.error(request, "Ссылка устарела или повреждена")
        return redirect("account")
    customer = Customer.objects.filter(pk=data["c"], email=data["e"]).first()
    if customer:
        customer.email_confirmed = True
        customer.save(update_fields=["email_confirmed"])
        messages.success(request, "Email подтверждён")
    return redirect("account")


@customer_required
@require_POST
def resend_confirmation(request):
    if rate_limited(request, "confirm_resend", 3, 600):
        messages.error(request, "Письмо уже отправлялось недавно — подождите несколько минут")
        return redirect("account")
    _send_confirmation(request, request.customer)
    messages.success(request, "Письмо отправлено повторно")
    return redirect("account")


def _guest_orders(customer):
    """Гостевые заказы на подтверждённый email клиента — привязываются только владельцу контакта."""
    if not customer.email or not customer.email_confirmed:
        return Order.objects.none()
    return Order.objects.filter(email__iexact=customer.email, customer__user__isnull=True)


@customer_required
def account(request):
    customer = request.customer
    return render(request, "customers/account.html", {
        "customer": customer,
        "loyalty": loyalty_state(customer),
        "orders": customer.orders.select_related("customer", "manager", "city", "version", "lead")[:5],
        "cars": customer.cars.select_related("version__body__model__brand")[:6],
        "addresses": customer.addresses.select_related("city"),
        "guest_orders": _guest_orders(customer),
        "profile_form": ProfileForm(instance=customer),
    })


@customer_required
@require_POST
def profile_update(request):
    form = ProfileForm(request.POST, instance=request.customer)
    if form.is_valid():
        form.save()
        if form.cleaned_data.get("city"):
            request.session["city_id"] = form.cleaned_data["city"].pk
        messages.success(request, "Профиль сохранён")
    else:
        messages.error(request, "Проверьте поля профиля: " + "; ".join(e for errs in form.errors.values() for e in errs))
    return redirect("account")


@customer_required
@require_POST
def link_guest_orders(request):
    customer = request.customer
    with transaction.atomic():
        for order in _guest_orders(customer).select_for_update():
            LoyaltyEntry.objects.filter(order=order).update(customer=customer)
            order.customer = customer
            order.save(update_fields=["customer"])
    messages.success(request, "Заказы привязаны к аккаунту")
    return redirect("account_orders")


@customer_required
def account_orders(request):
    return render(request, "customers/orders.html", {
        "orders": request.customer.orders.select_related("customer", "manager", "city", "version", "lead")
    })


@customer_required
def account_order(request, number):
    order = get_object_or_404(Order, number=number, customer=request.customer)
    return render(request, "orders/order_detail.html", {
        "order": order, "items": order.items.all(), "in_account": True, "online_payment": online_enabled(),
    })


@customer_required
def address_edit(request, pk=None):
    address = get_object_or_404(Address, pk=pk, customer=request.customer) if pk else None
    form = AddressForm(request.POST or None, instance=address)
    if request.method == "POST":
        if request.POST.get("delete") and address:
            address.delete()
            messages.success(request, "Адрес удалён. Старые заказы сохранили свой адрес.")
            return redirect("account")
        if form.is_valid():
            obj = form.save(commit=False)
            obj.customer = request.customer
            with transaction.atomic():
                if obj.is_default or not request.customer.addresses.exists():
                    request.customer.addresses.update(is_default=False)
                    obj.is_default = True
                obj.save()
            messages.success(request, "Адрес сохранён")
            return redirect("account")
    return render(request, "customers/address_form.html", {"form": form, "address": address})


# --- гараж ---------------------------------------------------------------------

@customer_required
def garage(request):
    """Гараж: машина на «сцене» с зонами тюнинга, проект под неё, прокачка и детали по разделам."""
    customer = request.customer
    cars = list(customer.cars.select_related("version__body__model__brand"))
    active = car_selection.from_request(request)
    selected = garage_service.pick_car(cars, active)
    # Машину, выбранную в подборе или каталоге, гараж не подменяет: в шапку ставим машину гаража,
    # только если там пусто. Сменить её — явное действие (кнопка «Детали для машины» или выбор в списке).
    if selected and active is None:
        car_selection.store(request, garage_service.selection_for(selected))
    # Машина из подбора, которой ещё нет в гараже, — предлагаем её сохранить.
    suggest = active if active and active.is_exact and not any(c.version_id == active.version.pk for c in cars) else None
    context = {"cars": cars, "selected": selected, "hide_car_chip": True, "suggest": suggest,
               "is_active": bool(selected and active and active.version and active.version.pk == selected.version_id)}
    if selected:
        index = cars.index(selected)
        context.update(garage_service.garage_state(customer, selected, request.GET.get("cat", "")))
        city = current_city(request)
        methods, method = _default_method(request, city)
        goods = [(line["product"], line["item"].qty) for line in context["project"].lines]
        options = [{"value": m, "label": DeliveryMethod(m).label, "quote": quote_delivery(city, m, goods)} for m in methods]
        quote = next((o["quote"] for o in options if o["value"] == method), None)
        context.update(city=city, cities=City.objects.filter(is_active=True), options=options, method=method, quote=quote,
                       project_full=context["project"].total + ((quote.cost or 0) if quote else 0))
        context.update(log_form=CarLogForm(initial={"date": timezone.localdate()}),
                       send_form=ProjectSendForm(initial={"phone": customer.phone}))
        context.update(
            position=index + 1,
            prev_car=cars[index - 1] if len(cars) > 1 else None,
            next_car=cars[(index + 1) % len(cars)] if len(cars) > 1 else None,
        )
    return render(request, "customers/garage.html", context)


def _back_to_garage(request):
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
        return redirect(target)
    return redirect(reverse("garage") + "#tuning")


@customer_required
@require_POST
def project_toggle(request, pk, product_id):
    """Положить деталь в проект машины или убрать из него."""
    car = get_object_or_404(GarageCar.objects.select_related("version__body__model__brand"), pk=pk,
                            customer=request.customer)
    product = get_object_or_404(Product, pk=product_id)
    action = request.POST.get("action")
    if action in ("inc", "dec"):
        # Степпер количества, как в корзине: не больше остатка для товаров «в наличии», ноль убирает позицию.
        item = get_object_or_404(ProjectItem, car=car, product=product)
        qty = item.qty + (1 if action == "inc" else -1)
        limit = qty_limit(product)
        if qty <= 0:
            item.delete()
            messages.info(request, f"«{product.name}» убрана из проекта {car.title}")
        elif action == "dec":
            item.qty = qty  # уменьшать можно всегда, даже если товар уже кончился
            item.save(update_fields=["qty"])
        elif limit <= 0:
            # Товар «в наличии» закончился: не даём положить в проект больше, чем есть на складе.
            messages.warning(request, f"«{product.name}» сейчас нет в наличии")
        else:
            item.qty = min(qty, limit)
            item.save(update_fields=["qty"])
        return _back_to_garage(request)
    if action == "remove":
        ProjectItem.objects.filter(car=car, product=product).delete()
        messages.info(request, f"«{product.name}» убрана из проекта {car.title}")
    elif not garage_service.fits(car, product):
        messages.error(request, f"«{product.name}» нет в продаже для {car.title} — менеджер может подобрать вручную.")
    else:
        ProjectItem.objects.get_or_create(car=car, product=product)
        messages.success(request, f"«{product.name}» в проекте {car.title}")
    return _back_to_garage(request)


@customer_required
@require_POST
def project_to_cart(request, pk):
    """Весь проект машины — в корзину с привязкой к этой машине. Проект после этого очищается."""
    car = get_object_or_404(GarageCar.objects.select_related("version__body__model__brand"), pk=pk,
                            customer=request.customer)
    moved, skipped, short = 0, [], []
    with transaction.atomic():
        for item in car.project.select_related("product"):
            product = item.product
            if not garage_service.fits(car, product) or not product.has_price:
                skipped.append(product.name)
                continue
            _, added = add_to_cart(request, product, item.qty, car.version)
            if not added:  # закончился на складе — пусть остаётся в проекте, а не исчезает
                short.append(product.name)
                continue
            if added < item.qty:
                # Перенесли только часть — остаток оставляем в проекте, иначе он молча пропадает.
                short.append(f"{product.name} (в корзине {added} из {item.qty})")
                item.qty -= added
                item.save(update_fields=["qty"])
            else:
                item.delete()
            moved += 1
    car_selection.store(request, garage_service.selection_for(car))
    if moved:
        messages.success(request, f"В корзине {moved} {plural(moved, 'деталь,детали,деталей')} для {car.title}")
    if skipped:
        messages.warning(request, "Остались в проекте (нет цены или больше не подходят): " + ", ".join(skipped))
    if short:
        messages.warning(request, "Не хватает на складе: " + ", ".join(short))
    return redirect("cart" if moved else "garage")


@customer_required
@require_POST
def project_send(request, pk):
    """Проект машины — менеджеру: подбор, проверка совместимости, установка. Повторная отправка обновляет обращение."""
    car = get_object_or_404(GarageCar.objects.select_related("version__body__model__brand"), pk=pk,
                            customer=request.customer)
    form = ProjectSendForm(request.POST)
    if not car.project.exists():
        messages.error(request, "В проекте пока нет деталей — добавьте хотя бы одну.")
    elif not form.is_valid():
        messages.error(request, "Проверьте телефон: " + " ".join(form.errors.get("phone", ["нужен для связи"])))
    elif rate_limited(request, "project", limit=5, window=3600):
        messages.error(request, "Слишком много отправок подряд — менеджер уже видит ваш проект.")
    else:
        data = form.cleaned_data
        customer = request.customer
        if not customer.phone:
            customer.phone = data["phone"]
            customer.save(update_fields=["phone"])
        lead, created = garage_service.project_lead(car, data["phone"], data["install"], data["comment"].strip())
        track(request, "project_lead", lead_id=lead.pk)
        if created:
            queue_email(customer.email, f"Проект {car.title} у менеджера",
                        f"Мы получили проект тюнинга для {car.title}. Менеджер проверит совместимость и сроки и "
                        "свяжется с вами.", related=f"lead:{lead.pk}")
            messages.success(request, f"Проект отправлен менеджеру — обращение #{lead.pk}. Свяжемся в рабочее время.")
        else:
            messages.success(request, f"Менеджер получил обновлённый проект — обращение #{lead.pk}.")
    return redirect(reverse("garage") + "#project")


@customer_required
@require_POST
def car_log_add(request, pk):
    car = get_object_or_404(GarageCar, pk=pk, customer=request.customer)
    form = CarLogForm(request.POST)
    if form.is_valid():
        entry = form.save(commit=False)
        entry.car = car
        entry.save()
        messages.success(request, f"Запись «{entry.title}» в истории {car.title}")
    else:
        errors = [e for field_errors in form.errors.values() for e in field_errors]
        messages.error(request, "Запись не добавлена: " + " ".join(errors))
    return redirect(reverse("garage") + "#history")


@customer_required
@require_POST
def car_log_delete(request, pk, entry_id):
    entry = get_object_or_404(CarLogEntry, pk=entry_id, car__pk=pk, car__customer=request.customer)
    entry.delete()
    messages.info(request, f"Запись «{entry.title}» удалена")
    return redirect(reverse("garage") + "#history")


@customer_required
def garage_edit(request, pk=None):
    car = get_object_or_404(GarageCar, pk=pk, customer=request.customer) if pk else None
    # Кузов выбирается на странице подбора (/car/?to=garage) и приходит сюда параметром ver.
    try:
        ver_id = int(request.GET.get("ver"))
    except (TypeError, ValueError):
        ver_id = None
    version = (selectable_versions().filter(pk=ver_id).select_related("body__model__brand").first()
               if ver_id else None)
    if car is None and request.method == "GET" and version is None:
        request.session.pop("garage_edit", None)
        return redirect(f"{reverse('car_picker')}?to=garage")
    initial = {"version": version.pk} if version else {}
    form = GarageCarForm(request.POST or None, request.FILES or None, instance=car, initial=initial)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.customer = request.customer
        with transaction.atomic():
            if obj.is_primary or not request.customer.cars.exclude(pk=obj.pk).exists():
                request.customer.cars.exclude(pk=obj.pk).update(is_primary=False)
                obj.is_primary = True
            obj.save()
        car_selection.store(request, garage_service.selection_for(obj))
        messages.success(request, f"{obj.title} в гараже")
        return redirect("garage")
    # Карточка выбранного кузова: из формы (после ошибки), из подбора или текущий у машины.
    shown = form.cleaned_data.get("version") if form.is_bound and hasattr(form, "cleaned_data") else None
    shown = shown or version or (car.version if car else None)
    duplicate = None
    if shown and request.method == "GET":
        duplicate = request.customer.cars.filter(version=shown).exclude(pk=car.pk if car else None).first()
    return render(request, "customers/garage_form.html", {
        "form": form, "car": car, "shown": shown, "duplicate": duplicate, "hide_car_chip": True,
        "change_url": f"{reverse('car_picker')}?to=garage" + (f"&edit={car.pk}" if car else ""),
    })


@customer_required
@require_POST
def garage_delete(request, pk):
    car = get_object_or_404(GarageCar, pk=pk, customer=request.customer)
    active = car_selection.from_request(request)
    if active and active.garage_car_id == car.pk:
        car_selection.store(request, None)
    title = car.title
    car.delete()  # справочник, товарные связи и история заказов не затрагиваются
    remaining = request.customer.cars.all()
    if remaining and not remaining.filter(is_primary=True).exists():
        first = remaining.first()
        first.is_primary = True
        first.save(update_fields=["is_primary"])
    messages.success(request, f"{title} удалена из гаража")
    return redirect("garage")


@customer_required
def garage_select(request, pk):
    car = get_object_or_404(GarageCar.objects.select_related("version__body__model__brand"), pk=pk,
                            customer=request.customer)
    selection = garage_service.selection_for(car)
    car_selection.store(request, selection)
    target = {"parts": reverse("parts"), "bodykit": reverse("bodykit"), "sale": reverse("sale"),
              "home": reverse("home")}.get(request.GET.get("to"))
    if target:
        return redirect(f"{target}?{selection.querystring()}")
    return redirect("garage")


# --- уведомления --------------------------------------------------------------

@customer_required
def notifications(request):
    customer = request.customer
    sub_form = SubscriptionForm(request.POST or None, instance=customer)
    if request.method == "POST":
        if request.POST.get("read_all"):
            customer.notifications.filter(read_at__isnull=True).update(read_at=timezone.now())
        elif sub_form.is_valid():
            sub_form.save()
            for car in customer.cars.all():
                car.notify = bool(request.POST.get(f"car_{car.pk}"))
                car.save(update_fields=["notify"])
            messages.success(request, "Настройки подписок сохранены")
        return redirect("notifications")
    return render(request, "customers/notifications.html", {
        "items": customer.notifications.select_related("product", "order")[:100],
        "sub_form": sub_form,
        "cars": customer.cars.select_related("version__body__model"),
    })


@customer_required
def notification_open(request, pk):
    item = get_object_or_404(Notification, pk=pk, customer=request.customer)
    if item.read_at is None:
        item.read_at = timezone.now()
        item.save(update_fields=["read_at"])
    try:
        return redirect(notification_link(item))
    except Http404:
        return redirect("notifications")
