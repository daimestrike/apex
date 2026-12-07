import uuid

from django.contrib import messages
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from cars import selection as car_selection
from catalog.models import Product, Publication
from core.models import City, DeliveryMethod
from core.consent import record_consent
from core.services import available_methods, current_city, quote_delivery, track
from customers.services import get_customer, loyalty_state
from orders import cart as cart_service
from orders.forms import AddToCartForm, CheckoutForm
from orders.models import CartItem, MockProviderPayment, Order
from orders.payments import (
    PaymentError, mock_provider_complete, online_enabled, process_webhook, reconcile, start_payment,
)
from orders.services import OrderError, create_order


def _loyalty_percent(request):
    return loyalty_state(get_customer(request)).percent


def _default_method(request, city):
    methods = available_methods(city)
    method = request.GET.get("method") or request.session.get("delivery_method")
    if method not in methods:
        method = methods[0] if methods else None
    if method:
        request.session["delivery_method"] = method
    return methods, method


def _delivery_options(city, methods, summary):
    """Способы получения со своей ценой: покупатель сравнивает их до выбора, а не после пересчёта."""
    goods = [(line.product, line.qty) for line in summary.lines]
    return [{"value": m, "label": DeliveryMethod(m).label, "quote": quote_delivery(city, m, goods)} for m in methods]


def cart_view(request):
    cart = cart_service.get_cart(request)
    city = current_city(request)
    methods, method = _default_method(request, city)
    summary = cart_service.summarize(cart, _loyalty_percent(request), city, method)
    selection = car_selection.from_request(request)
    return render(request, "orders/cart.html", {
        "summary": summary, "city": city, "cities": City.objects.filter(is_active=True),
        "options": _delivery_options(city, methods, summary) if summary.lines else [],
        "method": method, "loyalty": loyalty_state(get_customer(request)),
        "selection": selection,
    })


@require_POST
def cart_add(request, product_id):
    product = get_object_or_404(Product, pk=product_id, publication=Publication.PUBLISHED)
    if not product.has_price:
        return redirect(reverse("lead_form") + f"?kind=price&sku={product.sku}")
    form = AddToCartForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Укажите количество от 1 до 99")
        return redirect(product.get_absolute_url())
    selection = car_selection.from_request(request)
    version = selection.version if selection and selection.is_exact else None
    qty = form.cleaned_data["qty"]
    item, added = cart_service.add_item(request, product, qty, version)
    if added:
        track(request, "add_to_cart", sku=product.sku, qty=added)
    if added == qty:
        messages.success(request, f"«{product.name}» в корзине")
    elif item is not None:
        messages.warning(request, f"«{product.name}»: в наличии только {cart_service.qty_limit(product)}, "
                                  f"в корзине {item.qty}")
    else:
        messages.error(request, f"«{product.name}» закончился на складе")
        return redirect(product.get_absolute_url())
    nxt = request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        nxt = reverse("cart")
    return redirect(nxt)


@require_POST
def cart_update(request, item_id):
    cart = cart_service.get_cart(request)
    item = get_object_or_404(CartItem, pk=item_id, cart=cart)
    try:
        qty = int(request.POST.get("qty", ""))
    except ValueError:
        qty = None  # пустое поле — не повод удалять товар
    step = request.POST.get("step")
    if step in ("inc", "dec"):
        # Кнопки «−» и «+» меняют количество на один от сохранённого, а не от того, что набрано в поле.
        qty = item.qty + (1 if step == "inc" else -1)
    if request.POST.get("remove") or qty == 0:
        name = item.product.name
        item.delete()
        messages.success(request, f"«{name}» удалён из корзины")
    elif qty is None:
        messages.error(request, "Укажите количество числом")
    elif qty < 0 or qty > cart_service.MAX_QTY:
        messages.error(request, f"Количество должно быть от 1 до {cart_service.MAX_QTY}")
    else:
        limit = cart_service.qty_limit(item.product)
        if limit == 0:
            messages.warning(request, f"«{item.product.name}»: товара нет в наличии")
        else:
            if 0 < limit < qty:
                messages.warning(request, f"«{item.product.name}»: в наличии только {limit}")
                qty = limit
            item.qty = qty
            item.save(update_fields=["qty"])
    return redirect("cart")


def checkout(request):
    cart = cart_service.get_cart(request)
    if cart is None or not cart.items.exists():
        return redirect("cart")
    customer = get_customer(request)
    loyalty = loyalty_state(customer)

    data = request.POST if request.method == "POST" else None
    city = current_city(request)
    if data and data.get("city"):
        try:
            city_id = int(data.get("city"))
        except (TypeError, ValueError):
            city_id = None  # мусор в поле города не должен ронять оформление
        city = City.objects.filter(pk=city_id, is_active=True).first() or city
    methods = available_methods(city)
    method = (data.get("delivery_method") if data else None) or request.session.get("delivery_method")
    if method not in methods:
        method = methods[0] if methods else None

    addresses = list(customer.addresses.select_related("city")) if customer else []
    cars = []
    if customer:
        cars = [c.version for c in customer.cars.select_related("version__body__model__brand")]
    active = car_selection.from_request(request)
    if active and active.is_exact and active.version not in cars:
        cars.insert(0, active.version)
    for item in cart.items.exclude(version=None).select_related("version"):
        if item.version not in cars:
            cars.append(item.version)

    initial = {
        "idempotency_key": uuid.uuid4().hex,
        "city": city,
        "delivery_method": method,
        "version": active.version if active and active.is_exact else (cars[0] if cars else None),
    }
    if customer:
        initial.update(name=customer.name, phone=customer.phone, email=customer.email)
        default = customer.default_address
        if default and city and default.city_id == city.pk:
            initial["saved_address"] = str(default.pk)

    if data and "recalc" in data:
        # Пересчёт доставки: показываем введённое без ошибок валидации и без создания заказа.
        initial.update({k: v for k, v in data.items() if k not in ("csrfmiddlewaretoken", "recalc")})
        initial["city"], initial["delivery_method"] = city, method
        data = None
    form = CheckoutForm(data, initial=initial, methods=methods, addresses=addresses, car_choices=cars)
    summary = cart_service.summarize(cart, loyalty.percent, city, method)

    if data is not None and form.is_valid():
        clean = dict(form.cleaned_data)
        if summary.price_changes and clean.get("accept_prices"):
            cart_service.accept_price_changes(cart)
            summary = cart_service.summarize(cart, loyalty.percent, city, method)
            clean["accept_prices"] = True
        try:
            order, created = create_order(request, clean, summary, clean["idempotency_key"])
        except OrderError as exc:
            messages.error(request, str(exc))
        else:
            if created:
                record_consent(request, order, "order")
                cart.items.all().delete()
            request.session["delivery_method"] = method
            request.session.setdefault("my_orders", [])
            if order.number not in request.session["my_orders"]:
                request.session["my_orders"] = request.session["my_orders"] + [order.number]
            return redirect(order.get_absolute_url())
    elif request.method == "GET":
        track(request, "checkout_start", items=len(summary.lines))

    return render(request, "orders/checkout.html", {
        "form": form, "summary": summary, "city": city, "method": method, "loyalty": loyalty,
        "has_addresses": bool(addresses), "options": _delivery_options(city, methods, summary),
    })


def _order_for_viewer(request, number):
    order = get_object_or_404(Order, number=number)
    token = request.GET.get("t") or request.POST.get("t") or ""
    customer = get_customer(request)
    # Знание номера заказа не даёт доступа: нужен секретный токен из ссылки или владелец-аккаунт.
    if constant_time_compare(token, order.token):
        return order
    if customer and order.customer_id == customer.pk:
        return order
    raise Http404


def order_detail(request, number):
    order = _order_for_viewer(request, number)
    if request.GET.get("payment") == "return":
        # Возврат с платёжной страницы ничего не оплачивает — сверяем статус у провайдера.
        for payment in order.payments.filter(status="pending"):
            reconcile(payment)
        order.refresh_from_db()
    return render(request, "orders/order_detail.html", {"order": order, "items": order.items.all(),
                                                        "online_payment": online_enabled()})


@require_POST
def order_pay(request, number):
    order = _order_for_viewer(request, number)
    return_url = reverse("order_detail", args=[order.number]) + f"?t={order.token}&payment=return"
    try:
        url = start_payment(order, return_url)
    except PaymentError as exc:
        messages.error(request, str(exc))
        return redirect(order.get_absolute_url())
    return redirect(url)


def mock_provider(request, external_id):
    """Страница тестового провайдера. Сумма берётся с его стороны, а не из браузера. На боевом сервере её нет."""
    if not online_enabled():
        raise Http404
    remote = get_object_or_404(MockProviderPayment, external_id=external_id)
    if request.method == "POST":
        mock_provider_complete(external_id, request.POST.get("result") == "success")
        return redirect(remote.return_url)
    return render(request, "orders/mock_provider.html", {"remote": remote})


@csrf_exempt
@require_POST
def payment_webhook(request):
    try:
        result = process_webhook(request.body, request.headers.get("X-Signature", ""))
    except PaymentError as exc:
        return HttpResponseBadRequest(str(exc) or "bad webhook")
    return HttpResponse(result)
