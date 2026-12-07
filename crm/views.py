"""CRM: рабочее место сотрудников — заказы, обращения, клиенты, партнёры, очередь, аналитика."""
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.models import AnalyticsEvent, AuditLog, Outbox
from core.services import audit, deliver, format_rub, normalize_phone, rub_to_kop
from crm import forms as f
from crm import telegram
from crm.models import Lead, PartnerApplication, StaffComment, TelegramChat
from crm import dashboard as board
from crm.permissions import can_admin, can_content, can_prices, can_sales, require
from crm.services import create_manual_order, merge_customers, possible_duplicates
from crm.views_garage import client_garage
from customers.models import Customer, LoyaltyEntry
from customers.services import loyalty_state, notify_order
from orders import services as order_services
from orders.models import Order, OrderItem, OrderStatus, PaymentStatus, PaymentTerms
from orders.payments import reconcile
from orders.services import OrderError


def _as_int(value, default=0):
    """Число из формы без 500 на мусоре: «abc» превращается в default."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_money(value):
    """Копейки из поля ввода; нераспознанная сумма — None (форма покажет ошибку)."""
    try:
        return rub_to_kop(value)
    except (ArithmeticError, ValueError):
        return None


def _pk(value):
    """ID из формы или ссылки: мусор превращается в None, и объект просто не находится (404, а не 500)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _page(request, qs, size=30):
    return Paginator(qs, size).get_page(request.GET.get("page"))


def _comments(obj_type, obj_id):
    return StaffComment.objects.filter(object_type=obj_type, object_id=str(obj_id)).select_related("author")


def _add_comment(request, obj_type, obj_id):
    text = request.POST.get("text", "").strip()
    if text:
        StaffComment.objects.create(object_type=obj_type, object_id=str(obj_id), author=request.user, text=text)


@require("staff")
def dashboard(request):
    now = timezone.now()
    ctx = {"now": now, "attention": [], "catalog_attention": []}
    if can_sales(request.user):
        ctx.update({
            "tasks": board.tasks_for(request.user, now),
            "kpi": board.sales_kpi(30, now),
            "chart": board.daily_chart(14, now),
            "pipeline": board.pipeline(),
            "attention": board.attention(now),
            "recent_orders": Order.objects.select_related("customer", "manager", "city")[:6],
            "recent_leads": Lead.objects.select_related("assignee", "customer", "version", "garage_car")[:6],
        })
    if can_content(request.user):
        ctx["catalog_attention"] = board.catalog_attention()
    return render(request, "crm/dashboard.html", ctx)


@require("staff")
def search(request):
    """Поиск по всей CRM: заказ, обращение, клиент, товар. Точный номер заказа — сразу в карточку."""
    from catalog.models import Product

    q = request.GET.get("q", "").strip()
    results = {"orders": [], "leads": [], "clients": [], "products": []}
    if q:
        exact = Order.objects.filter(number__iexact=q).first()
        if exact and can_sales(request.user):
            return redirect("crm:order", pk=exact.pk)
        phone = normalize_phone(q)
        if can_sales(request.user):
            by_phone = Q(phone=phone) if phone else Q(pk__in=[])
            results["orders"] = Order.objects.filter(
                Q(number__icontains=q) | Q(name__icontains=q) | Q(email__icontains=q) | by_phone).distinct()[:10]
            by_pk = Q(pk=int(q)) if (q.isascii() and q.isdigit() and len(q) <= 9) else Q(pk__in=[])
            results["leads"] = Lead.objects.filter(
                Q(name__icontains=q) | Q(email__icontains=q) | Q(sku__iexact=q) | Q(car_text__icontains=q)
                | by_pk | by_phone)[:10]
            results["clients"] = Customer.objects.filter(
                Q(name__icontains=q) | Q(email__icontains=q) | by_phone).annotate(n_orders=Count("orders"))[:10]
        if can_content(request.user):
            results["products"] = Product.objects.filter(
                Q(sku__icontains=q) | Q(name__icontains=q) | Q(supplier_article__icontains=q))[:10]
    total = sum(len(v) for v in results.values())
    return render(request, "crm/search.html", {"q": q, "total": total, **results})


@require("sales")
@require_POST
def take(request, kind, pk):
    """«Взять себе» из списков, сводки и карточек: один клик вместо формы назначения."""
    model = {"order": Order, "lead": Lead}.get(kind)
    if model is None:
        raise Http404
    obj = get_object_or_404(model, pk=pk)
    title = f"Заказ {obj.number}" if kind == "order" else f"Обращение #{obj.pk}"
    if board.take(obj, request.user):
        audit(obj, "assigned", f"Взял(а) в работу: {request.user.first_name or request.user.username}",
              actor=request.user)
        messages.success(request, f"{title} — теперь вы ответственный")
    else:
        owner = obj.manager if kind == "order" else obj.assignee
        messages.error(request, f"{title} уже ведёт {owner.first_name or owner.username}")
    nxt = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect(f"crm:{kind}", pk=obj.pk)


# --- заказы -----------------------------------------------------------------------

@require("sales")
def orders(request):
    qs = Order.objects.select_related("customer", "manager")
    status = request.GET.get("status")
    if status:
        qs = qs.filter(status=status)
    pay = request.GET.get("pay")
    if pay == "held":  # деньги у магазина: оплачен, частично оплачен или возвращён не полностью
        qs = qs.filter(payment_status__in=board.MONEY_HELD)
    elif pay:
        qs = qs.filter(payment_status=pay)
    q = request.GET.get("q", "").strip()
    if q:
        phone = normalize_phone(q)
        qs = qs.filter(Q(number__icontains=q) | Q(name__icontains=q) | Q(email__icontains=q)
                       | Q(phone=phone or q) | Q(items__sku__iexact=q)).distinct()
    if request.GET.get("mine"):
        qs = qs.filter(manager=request.user)
    if request.GET.get("free"):
        qs = qs.filter(manager__isnull=True).exclude(status__in=board.CLOSED_ORDERS)
    if request.GET.get("overdue"):
        qs = qs.filter(next_action_at__lt=timezone.now()).exclude(status__in=board.CLOSED_ORDERS)
    if request.GET.get("delivery") == "unknown":
        qs = qs.filter(delivery_cost__isnull=True).exclude(status__in=board.CLOSED_ORDERS)
    counts = dict(Order.objects.values_list("status").annotate(n=Count("id")))
    tabs = [("", "Все", sum(counts.values()))] + [(v, label, counts.get(v, 0)) for v, label in OrderStatus.choices]
    return render(request, "crm/orders.html", {
        "page": _page(request, qs), "statuses": OrderStatus.choices, "pay_statuses": PaymentStatus.choices,
        "tabs": tabs, "now": timezone.now(),
    })


@require("sales")
def order_detail(request, pk):
    order = get_object_or_404(Order.objects.select_related("customer", "version", "lead"), pk=pk)
    if request.method == "POST":
        try:
            _order_action(request, order)
        except OrderError as exc:
            messages.error(request, str(exc))
        return redirect("crm:order", pk=order.pk)
    order.refresh_from_db()
    return render(request, "crm/order_detail.html", {
        "order": order,
        "steps": board.order_steps(order), "next": board.order_next(order), "now": timezone.now(),
        "items": order.items.select_related("product", "compat_decided_by").prefetch_related("refund_items"),
        "assign_form": f.AssignForm(initial={"manager": order.manager, "next_action_at": order.next_action_at,
                                             "next_action_note": order.next_action_note}),
        "delivery_form": f.DeliveryCostForm(initial={
            "delivery_cost": order.delivery_cost, "delivery_payer": order.delivery_payer,
            "delivery_carrier": order.delivery_carrier, "delivery_note": order.delivery_note}),
        "delivery_status_form": f.DeliveryStatusForm(initial={"delivery_status": order.delivery_status}),
        "payments": order.payments.prefetch_related("events"),
        "refunds": order.refunds.prefetch_related("items__order_item"),
        "log": AuditLog.objects.filter(object_type="order", object_id=str(order.pk)).select_related("actor"),
        "comments": _comments("order", order.pk),
        "compat_choices": OrderItem.Compat.choices,
        "statuses": OrderStatus,
        "payment_terms": PaymentTerms.choices,
        "loyalty": loyalty_state(order.customer),
    })


def _order_action(request, order):
    action = request.POST.get("action")
    user = request.user
    post = request.POST
    if action in ("item", "delivery", "compat", "terms") and order.status in (
        OrderStatus.FULFILLED, OrderStatus.CANCELLED
    ):
        # Формы этих действий скрыты для закрытых заказов; проверка на сервере не даёт обойти интерфейс.
        raise OrderError("Закрытый заказ нельзя менять")
    if action == "comment":
        _add_comment(request, "order", order.pk)
    elif action == "assign":
        form = f.AssignForm(post)
        if form.is_valid():
            order.manager = form.cleaned_data["manager"]
            order.next_action_at = form.cleaned_data["next_action_at"]
            order.next_action_note = form.cleaned_data["next_action_note"]
            order.save()
            audit(order, "assigned", f"Ответственный: {order.manager or '—'}; {order.next_action_note}", actor=user)
    elif action == "delivery":
        form = f.DeliveryCostForm(post)
        if not form.is_valid():
            raise OrderError("Проверьте стоимость доставки")
        old = order.delivery_cost
        order = order_services.reopen_for_changes(order, user, "Изменена доставка — требуется повторное подтверждение")
        for key, value in form.cleaned_data.items():
            setattr(order, key, value)
        order.delivery_is_final = True
        order.save()
        audit(order, "delivery", f"Доставка {format_rub(old) or '—'} → {format_rub(order.delivery_cost)}, "
                                 f"{order.get_delivery_payer_display()}", actor=user)
        order_services.settle_after_change(order, user)
    elif action == "compat":
        item = get_object_or_404(OrderItem, pk=_pk(post.get("item")), order=order)
        status, reason = post.get("compat_status"), post.get("compat_reason", "").strip()
        if status not in OrderItem.Compat.values or not reason:
            raise OrderError("Выберите решение и укажите основание")
        old = item.get_compat_status_display()
        item.compat_status, item.compat_reason = status, reason
        item.compat_decided_by, item.compat_decided_at = user, timezone.now()
        item.save()
        audit(order, "compat", f"{item.sku}: {old} → {item.get_compat_status_display()} ({reason})", actor=user)
    elif action == "item":
        if not can_prices(user):
            raise OrderError("Изменять цены может только старший менеджер или администратор")
        item = get_object_or_404(OrderItem, pk=_pk(post.get("item")), order=order)
        price, qty = _as_money(post.get("unit_price")), _as_int(post.get("qty"))
        if price is None or price < 0 or qty < 1:
            raise OrderError("Цена и количество должны быть положительными")
        order = order_services.reopen_for_changes(order, user, f"Изменена позиция {item.sku}")
        audit(order, "item", f"{item.sku}: {format_rub(item.unit_price)} × {item.qty} → {format_rub(price)} × {qty}",
              actor=user)
        if item.base_price is None or price > item.base_price:
            item.base_price = price
        item.unit_price, item.qty, item.line_total = price, qty, price * qty
        item.save()
        order_services.recalc(order)
        order_services.settle_after_change(order, user)
    elif action == "confirm":
        hours = _as_int(post.get("valid_hours"))
        hours = hours if hours > 0 else None  # отрицательный срок сделал бы предложение сразу просроченным
        order_services.confirm_order(order, user, hours)
        messages.success(request, "Заказ подтверждён, клиент уведомлён")
    elif action == "status":
        order_services.set_status(order, post.get("status"), user, post.get("reason", "").strip())
    elif action == "delivery_status":
        form = f.DeliveryStatusForm(post)
        if form.is_valid():
            old = order.get_delivery_status_display()
            order.delivery_status = form.cleaned_data["delivery_status"]
            order.save(update_fields=["delivery_status", "updated"])
            audit(order, "delivery_status", f"{old} → {order.get_delivery_status_display()}", actor=user)
            notify_order(order, f"Доставка заказа {order.number}: {order.get_delivery_status_display()}")
    elif action == "terms":
        terms = post.get("payment_terms")
        if terms in PaymentTerms.values and terms != order.payment_terms:
            order = order_services.reopen_for_changes(order, user, "Изменены условия оплаты")
            order.payment_terms = terms
            order.save(update_fields=["payment_terms", "updated"])
            audit(order, "terms", PaymentTerms(terms).label, actor=user)
    elif action == "mark_paid":
        amount = _as_money(post.get("amount"))
        if not amount or amount <= 0:
            raise OrderError("Укажите сумму")
        order_services.mark_paid_manual(order, user, amount, post.get("method", "cash"), post.get("document", ""))
    elif action == "refund":
        if not can_prices(user):
            raise OrderError("Возвраты оформляет старший менеджер или администратор")
        quantities = {}
        for item in order.items.all():
            raw = (post.get(f"refund_{item.pk}", "0") or "0").strip()
            quantities[item.pk] = max(_as_int(raw, 0), 0)
        order_services.refund(order, quantities, post.get("reason", "").strip(), user)
        messages.success(request, "Возврат оформлен")
    elif action == "reconcile":
        for payment in order.payments.all():
            reconcile(payment)
        messages.info(request, "Статусы платежей сверены с провайдером")


@require("sales")
def order_create(request):
    customer = Customer.objects.filter(pk=_pk(request.GET.get("customer") or request.POST.get("customer"))).first()
    lead = Lead.objects.filter(pk=_pk(request.GET.get("lead") or request.POST.get("lead"))).first()
    initial = {}
    source = lead or customer
    if source:
        initial = {"name": source.name, "phone": source.phone, "email": source.email, "city": source.city}
    if lead:
        project = list(lead.garage_car.project.select_related("product")) if lead.garage_car_id else []
        lines = "\n".join(f"{i.product.sku} {i.qty}" for i in project) or (f"{lead.sku} 1" if lead.sku else "")
        initial.update(version=lead.version_id, lines=lines)
    form = f.ManualOrderForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        if customer is None:
            customer = lead.customer if lead and lead.customer else Customer.objects.create(
                name=data["name"], phone=data["phone"], email=data.get("email", ""), city=data["city"])
        if lead and lead.customer is None:
            lead.customer = customer
            lead.save(update_fields=["customer"])
        order = create_manual_order(customer, data, request.user, lead)
        messages.success(request, f"Заказ {order.number} создан")
        return redirect("crm:order", pk=order.pk)
    return render(request, "crm/order_create.html", {"form": form, "customer": customer, "lead": lead})


# --- обращения ----------------------------------------------------------------------

@require("sales")
def leads(request):
    qs = Lead.objects.select_related("assignee", "version__body__model")
    status, kind = request.GET.get("status"), request.GET.get("kind")
    if status:
        qs = qs.filter(status=status)
    elif not request.GET.get("all"):
        qs = qs.exclude(status__in=[Lead.Status.WON, Lead.Status.CLOSED])
    if kind:
        qs = qs.filter(kind=kind)
    if request.GET.get("mine"):
        qs = qs.filter(assignee=request.user)
    if request.GET.get("free"):
        qs = qs.filter(assignee__isnull=True)
    if request.GET.get("overdue"):
        qs = qs.filter(next_action_at__lt=timezone.now())
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(phone__icontains=normalize_phone(q) or q) | Q(sku__iexact=q))
    counts = dict(Lead.objects.values_list("status").annotate(n=Count("id")))
    return render(request, "crm/leads.html", {
        "page": _page(request, qs), "statuses": [(k, v, counts.get(k, 0)) for k, v in Lead.Status.choices],
        "kinds": Lead.Kind.choices, "now": timezone.now(),
    })


@require("sales")
def lead_detail(request, pk):
    lead = get_object_or_404(Lead.objects.select_related("customer", "version", "product"), pk=pk)
    form = f.LeadUpdateForm(instance=lead)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "comment":
            _add_comment(request, "lead", lead.pk)
        elif action == "update":
            old = lead.get_status_display()
            form = f.LeadUpdateForm(request.POST, instance=lead)
            if form.is_valid():
                lead = form.save()
                audit(lead, "update", f"{old} → {lead.get_status_display()} {lead.close_reason}", actor=request.user)
                return redirect("crm:lead", pk=lead.pk)
        elif action == "link_customer":
            customer = Customer.objects.filter(pk=_pk(request.POST.get("customer"))).first()
            if request.POST.get("create"):
                customer = Customer.objects.create(name=lead.name, phone=lead.phone, email=lead.email, city=lead.city)
            if customer:
                lead.customer = customer
                lead.save(update_fields=["customer"])
                audit(lead, "customer", f"Привязан клиент #{customer.pk}", actor=request.user)
        if action != "update":
            return redirect("crm:lead", pk=lead.pk)
    candidates = Customer.objects.filter(Q(phone=lead.phone) | Q(email__iexact=lead.email or "-")).filter(
        merged_into__isnull=True)[:5]
    return render(request, "crm/lead_detail.html", {
        "lead": lead, "form": form, "steps": board.lead_steps(lead), "now": timezone.now(), "comments": _comments("lead", lead.pk), "candidates": candidates,
        "log": AuditLog.objects.filter(object_type="lead", object_id=str(lead.pk)),
    })


@require("sales")
def lead_create(request):
    form = f.LeadCreateForm(request.POST or None, initial={"customer": request.GET.get("customer")})
    customer = Customer.objects.filter(pk=_pk(request.GET.get("customer") or request.POST.get("customer"))).first()
    if customer and request.method == "GET":
        form = f.LeadCreateForm(initial={"name": customer.name, "phone": customer.phone, "email": customer.email,
                                         "city": customer.city})
    if request.method == "POST" and form.is_valid():
        lead = form.save(commit=False)
        lead.customer = customer
        lead.assignee = request.user
        lead.save()
        audit(lead, "created", "Создано сотрудником", actor=request.user)
        return redirect("crm:lead", pk=lead.pk)
    return render(request, "crm/form.html", {"form": form, "title": "Новое обращение",
                                             "hidden": {"customer": customer.pk if customer else ""}})


# --- клиенты -------------------------------------------------------------------------

@require("sales")
def clients(request):
    qs = Customer.objects.filter(merged_into__isnull=True).select_related("city", "user").order_by("-created").annotate(
        n_orders=Count("orders", distinct=True), n_cars=Count("cars", distinct=True))
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(phone=normalize_phone(q) or q))
    return render(request, "crm/clients.html", {"page": _page(request, qs)})


@require("sales")
def client_detail(request, pk):
    customer = get_object_or_404(Customer.objects.select_related("city", "user"), pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "comment":
            _add_comment(request, "customer", customer.pk)
        elif action == "edit":
            form = f.ClientForm(request.POST, instance=customer)
            if form.is_valid():
                form.save()
                audit(customer, "edit", "Изменены данные клиента", actor=request.user)
            else:
                messages.error(request, "Проверьте данные клиента")
        elif action == "adjust":
            if not can_admin(request.user):
                messages.error(request, "Корректировать оборот может только администратор")
            else:
                amount, reason = _as_money(request.POST.get("amount")), request.POST.get("reason", "").strip()
                if not amount or not reason:
                    messages.error(request, "Укажите сумму и причину")
                else:
                    LoyaltyEntry.objects.create(customer=customer, kind=LoyaltyEntry.Kind.MANUAL, amount=amount,
                                                reason=reason, author=request.user)
                    audit(customer, "loyalty_manual", f"{format_rub(amount)}: {reason}", actor=request.user)
        elif action == "merge":
            source = get_object_or_404(Customer, pk=_pk(request.POST.get("source")))
            try:
                merge_customers(customer, source, request.user)
                messages.success(request, f"Клиент #{source.pk} объединён с этой карточкой")
            except ValueError as exc:
                messages.error(request, str(exc))
        return redirect("crm:client", pk=customer.pk)
    orders = customer.orders.select_related("customer", "manager", "city", "version", "lead").all()
    live = orders.exclude(status=OrderStatus.CANCELLED)
    paid = live.filter(payment_status__in=board.PAID)
    spent = paid.aggregate(s=Sum("items_total"))["s"] or 0
    last = orders.first()
    stats = {
        "orders": live.count(), "spent": spent, "avg": spent // paid.count() if paid.count() else None,
        "last": last.created if last else None,
        "open_leads": customer.leads.exclude(status__in=board.CLOSED_LEADS).count(),
        "open_orders": live.exclude(status=OrderStatus.FULFILLED).count(),
    }
    return render(request, "crm/client_detail.html", {
        "customer": customer, "stats": stats,
        "form": f.ClientForm(instance=customer),
        "orders": orders,
        "leads": customer.leads.select_related("assignee"),
        "garage": client_garage(customer),
        "addresses": customer.addresses.select_related("city"),
        "loyalty": loyalty_state(customer),
        "ledger": customer.loyalty_entries.select_related("order", "author")[:50],
        "duplicates": possible_duplicates(customer),
        "comments": _comments("customer", customer.pk),
    })


@require("sales")
def client_create(request):
    form = f.ClientForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        customer = form.save()
        audit(customer, "created", "Создан сотрудником", actor=request.user)
        return redirect("crm:client", pk=customer.pk)
    return render(request, "crm/form.html", {"form": form, "title": "Новый клиент"})


# --- партнёры -----------------------------------------------------------------------

@require("sales")
def partners(request):
    qs = PartnerApplication.objects.select_related("assignee")
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    return render(request, "crm/partners.html", {"page": _page(request, qs),
                                                 "statuses": PartnerApplication.Status.choices})


@require("sales")
def partner_detail(request, pk):
    app = get_object_or_404(PartnerApplication, pk=pk)
    form = f.PartnerUpdateForm(instance=app)
    if request.method == "POST":
        if request.POST.get("action") == "comment":
            _add_comment(request, "partner", app.pk)
            return redirect("crm:partner", pk=app.pk)
        form = f.PartnerUpdateForm(request.POST, instance=app)
        if form.is_valid():
            form.save()
            audit(app, "update", f"{app.get_status_display()}: {app.internal_reason}", actor=request.user)
            return redirect("crm:partner", pk=app.pk)
    return render(request, "crm/partner_detail.html", {
        "app": app, "form": form, "comments": _comments("partner", app.pk),
        "log": AuditLog.objects.filter(object_type="partnerapplication", object_id=str(app.pk)),
    })


# --- служебное -------------------------------------------------------------------------

@require("sales")
def outbox(request):
    if request.method == "POST":
        message = get_object_or_404(Outbox, pk=_pk(request.POST.get("id")))
        deliver(message)
        messages.info(request, f"Повторная отправка: {message.get_status_display()}")
        return redirect("crm:outbox")
    qs = Outbox.objects.all()
    if request.GET.get("failed"):
        qs = qs.filter(status=Outbox.Status.FAILED)
    return render(request, "crm/outbox.html", {"page": _page(request, qs)})


@require("sales")
def telegram_settings(request):
    """Подключение чатов Telegram для уведомлений. Менеджер видит свои чаты, администратор — все."""
    chats = TelegramChat.objects.select_related("user")
    if not can_admin(request.user):
        chats = chats.filter(user=request.user)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "off":
            chat = get_object_or_404(chats, pk=_pk(request.POST.get("id")))
            telegram.disconnect(chat.chat_id, actor=request.user, why="Отключено в CRM")
            messages.info(request, f"Уведомления в «{chat}» отключены")
        elif action == "add" and can_admin(request.user):
            raw = request.POST.get("chat_id", "").strip().replace(" ", "")
            digits = raw[1:] if raw.startswith("-") else raw
            if not (digits.isascii() and digits.isdigit() and 5 <= len(digits) <= 16):
                messages.error(request, "Telegram ID — это число, например 320556174")
            else:
                chat, _created = telegram.add_by_id(int(raw), request.user)
                if chat.confirmed:
                    messages.info(request, f"Чат {raw} уже подключён")
                else:
                    messages.info(request, f"Чат {raw} добавлен. Уведомления пойдут, когда в нём нажмут «Старт» "
                                           f"в боте @{settings.TELEGRAM_BOT_USERNAME}")
        elif action == "test":
            sent = telegram.queue("✅ Проверка: уведомления APEX STYLE приходят в этот чат.", related="telegram:test",
                                  chats=chats)
            messages.info(request, f"Тестовое сообщение поставлено в очередь: {len(sent)} чат(ов). Придёт в течение минуты.")
        return redirect("crm:telegram")
    return render(request, "crm/telegram.html", {"chats": chats, "links": telegram.link_urls(request.user) if telegram.enabled() else None,
                                                  "bot": settings.TELEGRAM_BOT_USERNAME,
                                                  "can_add": can_admin(request.user), "down": telegram.health()})


FUNNEL = ["product_view", "add_to_cart", "checkout_start", "order_created", "payment_confirmed"]


@require("admin")
def analytics(request):
    days = min(max(_as_int(request.GET.get("days"), 30), 1), 3650)  # мусор в ?days= не должен ронять отчёт
    since = timezone.now() - timedelta(days=days)
    events = AnalyticsEvent.objects.filter(created__gte=since)
    counts = dict(events.values_list("name").annotate(n=Count("id")))
    visitors = dict(events.values_list("name").annotate(n=Count("visitor", distinct=True)))
    empty = events.filter(name="empty_search").values_list("data__query").annotate(n=Count("id")).order_by("-n")[:15]
    top_skus = events.filter(name="product_view").values_list("sku").annotate(n=Count("id")).order_by("-n")[:10]
    orders = Order.objects.filter(created__gte=since)
    live = orders.exclude(status=OrderStatus.CANCELLED)
    sources = orders.values_list("utm_source").annotate(n=Count("id")).order_by("-n")
    return render(request, "crm/analytics.html", {
        "days": days, "counts": sorted(counts.items(), key=lambda kv: -kv[1]),
        "funnel": [(name, counts.get(name, 0), visitors.get(name, 0)) for name in FUNNEL],
        "empty": empty, "top_skus": top_skus, "sources": sources,
        # Как в сводке: оплаченным считаем и частичный возврат — деньги по заказу уже поступили.
        "revenue": live.filter(payment_status__in=board.PAID).aggregate(s=Sum("items_total"))["s"] or 0,
        "orders_count": live.count(),
    })


@require("admin")
def audit_log(request):
    qs = AuditLog.objects.select_related("actor")
    if request.GET.get("type"):
        qs = qs.filter(object_type=request.GET["type"])
    return render(request, "crm/audit.html", {"page": _page(request, qs, 100)})


@require("admin")
def staff(request):
    users = get_user_model().objects.filter(is_staff=True).prefetch_related("groups").order_by("username")
    return render(request, "crm/staff.html", {"users": users})


@require("admin")
def staff_edit(request, pk=None):
    User = get_user_model()
    user = get_object_or_404(User, pk=pk, is_staff=True) if pk else None
    initial = {}
    if user:
        initial = {"email": user.email or user.username, "first_name": user.first_name, "is_active": user.is_active,
                   "roles": list(user.groups.values_list("name", flat=True))}
    form = f.StaffForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        if user is None and not form.cleaned_data.get("password"):
            form.add_error("password", "Задайте пароль новому сотруднику")
        elif User.objects.filter(
            Q(username__iexact=form.cleaned_data["email"]) | Q(email__iexact=form.cleaned_data["email"])
        ).exclude(pk=getattr(user, "pk", None)).exists():
            form.add_error("email", "Пользователь с таким email уже есть")
        else:
            with transaction.atomic():
                saved = form.save(user)
            audit(saved, "staff", f"Роли: {', '.join(form.cleaned_data['roles'])}", actor=request.user)
            return redirect("crm:staff")
    return render(request, "crm/form.html", {"form": form, "title": "Сотрудник" if user else "Новый сотрудник"})
