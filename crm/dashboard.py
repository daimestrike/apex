"""Сводка CRM: задачи сотрудника, показатели продаж, воронка заказов и то, что требует внимания."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Count, F, Q, Sum
from django.urls import reverse
from django.utils import timezone

from core.models import Outbox
from crm.models import Lead, PartnerApplication
from customers.models import GarageCar
from orders.models import Order, OrderStatus, PaymentStatus

CLOSED_ORDERS = [OrderStatus.FULFILLED, OrderStatus.CANCELLED]
MONEY_HELD = [PaymentStatus.PAID, PaymentStatus.PARTIAL, PaymentStatus.PARTIAL_REFUND]
CLOSED_LEADS = [Lead.Status.WON, Lead.Status.CLOSED]
PAID = [PaymentStatus.PAID, PaymentStatus.PARTIAL, PaymentStatus.PARTIAL_REFUND]
PIPELINE = [OrderStatus.NEW, OrderStatus.CHECKING, OrderStatus.CONFIRMED, OrderStatus.PICKING, OrderStatus.READY]


@dataclass
class Task:
    kind: str  # order | lead
    title: str
    subtitle: str
    note: str
    due: datetime | None
    url: str
    overdue: bool
    mine: bool
    pk: int = 0


def tasks_for(user, now=None, limit=12) -> list[Task]:
    """Следующие действия до конца дня: свои и ничьи, просроченные сверху. Новые обращения без ответственного — тоже задача."""
    now = now or timezone.now()
    end_of_day = timezone.localtime(now).replace(hour=23, minute=59, second=59)
    mine_or_free = Q(manager=user) | Q(manager__isnull=True)
    orders = (Order.objects.filter(mine_or_free, next_action_at__lte=end_of_day).exclude(status__in=CLOSED_ORDERS)
              .select_related("manager")[:limit])
    tasks = [Task("order", f"Заказ {o.number}", f"{o.name} · {o.get_status_display().lower()}",
                  o.next_action_note or "Следующее действие", o.next_action_at,
                  reverse("crm:order", args=[o.pk]), o.next_action_at < now, o.manager_id == user.pk, o.pk)
             for o in orders]
    leads = (Lead.objects.filter(Q(assignee=user) | Q(assignee__isnull=True))
             .filter(Q(next_action_at__lte=end_of_day) | Q(status=Lead.Status.NEW, assignee__isnull=True))
             .exclude(status__in=CLOSED_LEADS)[:limit])
    for lead in leads:
        due = lead.next_action_at
        tasks.append(Task("lead", f"Обращение #{lead.pk}", f"{lead.name} · {lead.get_kind_display().lower()}",
                          lead.next_action_note or ("Взять в работу и связаться" if lead.status == Lead.Status.NEW else
                                                    "Следующее действие"),
                          due, reverse("crm:lead", args=[lead.pk]), bool(due and due < now), lead.assignee_id == user.pk,
                          lead.pk))
    far = now + timedelta(days=365)
    tasks.sort(key=lambda t: (not t.overdue, t.due or far))
    return tasks[:limit]


def sales_kpi(days=30, now=None):
    """Выручка (оплаченные заказы), число заказов, средний чек и конверсия обращений — с изменением к прошлому периоду."""
    now = now or timezone.now()
    since, before = now - timedelta(days=days), now - timedelta(days=2 * days)

    def period(start, end):
        orders = Order.objects.filter(created__gte=start, created__lt=end).exclude(status=OrderStatus.CANCELLED)
        paid = orders.filter(payment_status__in=PAID)
        revenue = paid.aggregate(s=Sum("items_total"))["s"] or 0
        leads = Lead.objects.filter(created__gte=start, created__lt=end)
        won = leads.filter(status=Lead.Status.WON).count()
        n_leads = leads.count()
        return {"revenue": revenue, "orders": orders.count(), "paid": paid.count(),
                "avg": round(revenue / paid.count() / 100) * 100 if paid.count() else 0,  # до рубля
                "leads": n_leads, "conversion": round(100 * won / n_leads) if n_leads else 0}

    cur, prev = period(since, now), period(before, since)

    def delta(key):
        if not prev[key]:
            return None
        return round(100 * (cur[key] - prev[key]) / prev[key])

    return {"days": days, **cur, "revenue_delta": delta("revenue"), "orders_delta": delta("orders")}


def daily_chart(days=14, now=None):
    """Заказы по дням: число и сумма; высота столбца — доля от максимума."""
    now = timezone.localtime(now or timezone.now())
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = {d: {"n": 0, "sum": 0} for d in (start.date() + timedelta(days=i) for i in range(days))}
    for created, total in (Order.objects.filter(created__gte=start).exclude(status=OrderStatus.CANCELLED)
                           .values_list("created", "items_total")):
        day = timezone.localtime(created).date()
        if day in rows:
            rows[day]["n"] += 1
            rows[day]["sum"] += total
    top = max([r["sum"] for r in rows.values()] + [1])
    return [{"day": d, "n": r["n"], "sum": r["sum"], "pct": max(3, round(100 * r["sum"] / top)) if r["sum"] else 0,
             "today": d == now.date()} for d, r in rows.items()]


def pipeline():
    counts = dict(Order.objects.filter(status__in=PIPELINE).values_list("status").annotate(n=Count("id")))
    sums = dict(Order.objects.filter(status__in=PIPELINE).values_list("status").annotate(s=Sum("items_total")))
    url = reverse("crm:orders")
    return [{"status": s, "label": OrderStatus(s).label, "n": counts.get(s, 0), "sum": sums.get(s) or 0,
             "url": f"{url}?status={s}"} for s in PIPELINE]


def attention(now=None):
    """Что требует реакции — только ненулевые пункты, от важного к фоновому."""
    now = now or timezone.now()
    orders_url, leads_url = reverse("crm:orders"), reverse("crm:leads")
    items = [
        ("bad", Order.objects.filter(next_action_at__lt=now).exclude(status__in=CLOSED_ORDERS).count(),
         "заказов с просроченным действием", f"{orders_url}?overdue=1"),
        # Деньги по отменённому заказу: вернуть клиенту (или восстановить заказ). Задачи по закрытым заказам
        # в «сегодня» не попадают, поэтому отдельный пункт.
        ("bad", Order.objects.filter(status=OrderStatus.CANCELLED, payment_status__in=MONEY_HELD).count(),
         "отменённых заказов с оплатой — нужен возврат", f"{orders_url}?status=cancelled&pay=held"),
        ("bad", Outbox.objects.filter(status=Outbox.Status.FAILED).count(), "писем не отправлено",
         reverse("crm:outbox") + "?failed=1"),
        ("accent", Lead.objects.filter(status=Lead.Status.NEW).count(), "новых обращений", f"{leads_url}?status=new"),
        ("accent", Order.objects.filter(status=OrderStatus.NEW).count(), "новых заказов", f"{orders_url}?status=new"),
        ("warn", Order.objects.filter(delivery_cost__isnull=True).exclude(status__in=CLOSED_ORDERS).count(),
         "заказов без расчёта доставки", f"{orders_url}?delivery=unknown"),
        ("warn", Order.objects.filter(payment_status=PaymentStatus.AWAITING).exclude(status=OrderStatus.CANCELLED).count(),
         "ждут оплаты", f"{orders_url}?pay=awaiting"),
        ("muted", PartnerApplication.objects.filter(status=PartnerApplication.Status.NEW).count(), "заявок партнёров",
         reverse("crm:partners") + "?status=new"),
        ("muted", free_projects(), "проектов в гаражах без обращения", reverse("crm:projects") + "?state=free"),
    ]
    from crm import telegram

    down = telegram.health(now)
    if down:
        since = timezone.localtime(down["since"]).strftime("%d.%m %H:%M")
        items.insert(0, ("bad", 1, f"Telegram-бот без связи с {since} — уведомления не уходят", reverse("crm:telegram")))
    return [{"tone": tone, "n": n, "label": label, "url": url} for tone, n, label, url in items if n]


def catalog_attention():
    from catalog.models import Compatibility, Product, Publication

    url = reverse("crm:products")
    # Наличие — это свободный остаток, а не складской: товар с полностью зарезервированным остатком
    # покупателю недоступен, хотя stock > 0. Проверка совместимости — только по «показываемым» статусам,
    # иначе опубликованный товар с единственной связью «не подходит» выпадает из контроля.
    items = [
        ("muted", Product.objects.filter(publication=Publication.DRAFT).count(), "черновиков товаров",
         f"{url}?publication=draft"),
        ("warn", Product.objects.filter(publication=Publication.PUBLISHED, sale_mode="in_stock",
                                        stock__lte=F("reserved")).count(),
         "в наличии, но свободного остатка нет", f"{url}?publication=published&zero_stock=1"),
        ("warn", Product.objects.filter(publication=Publication.PUBLISHED, is_universal=False)
         .exclude(compatibility__status__in=Compatibility.LISTED).count(),
         "опубликованных без привязки к кузову", f"{url}?publication=published&nocompat=1"),
    ]
    return [{"tone": tone, "n": n, "label": label, "url": url} for tone, n, label, url in items if n]


def free_projects():
    """Машины с собранным проектом, по которому никто не работает."""
    return (GarageCar.objects.filter(project__isnull=False)
            .exclude(leads__status__in=[s for s in Lead.Status.values if s not in CLOSED_LEADS])
            .distinct().count())


def sidebar_counters():
    """Счётчики в меню CRM: что ждёт первого касания."""
    return {
        "leads": Lead.objects.filter(status=Lead.Status.NEW).count(),
        "orders": Order.objects.filter(status=OrderStatus.NEW).count(),
        "partners": PartnerApplication.objects.filter(status=PartnerApplication.Status.NEW).count(),
        "outbox": Outbox.objects.filter(status=Outbox.Status.FAILED).count(),
        "projects": free_projects(),
    }


STEPS = [*PIPELINE, OrderStatus.FULFILLED]


def order_steps(order):
    """Путь заказа для шкалы в карточке: пройдено, текущий шаг, впереди. Отменённый заказ шкалу не показывает."""
    if order.status == OrderStatus.CANCELLED:
        return []
    current = STEPS.index(order.status) if order.status in STEPS else 0
    return [{"label": OrderStatus(s).label, "state": "done" if i < current else "current" if i == current else "todo"}
            for i, s in enumerate(STEPS)]


LEAD_STEPS = [Lead.Status.NEW, Lead.Status.IN_PROGRESS, Lead.Status.OFFER, Lead.Status.AGREEMENT, Lead.Status.WON]


def lead_steps(lead):
    """Этапы обращения; закрытое без заказа шкалу не показывает."""
    if lead.status == Lead.Status.CLOSED:
        return []
    current = LEAD_STEPS.index(lead.status)
    return [{"label": Lead.Status(s).label, "state": "done" if i < current or s == Lead.Status.WON == lead.status
             else "current" if i == current else "todo"} for i, s in enumerate(LEAD_STEPS)]


def order_next(order):
    """Главный шаг по заказу сейчас и что ему мешает — чтобы менеджер не искал нужную кнопку среди всех действий.

    action: confirm | status (с полем status) | None — когда шаг за клиентом или заказ закрыт.
    checks: условия шага; required=False — подсказка, которая не блокирует.
    """
    from orders.models import OrderItem, PaymentTerms

    S = OrderStatus
    prepay = order.payment_terms == PaymentTerms.PREPAY
    paid_ok = not prepay or (order.fully_paid and order.payment_status != PaymentStatus.REFUNDED)
    if order.status in (S.NEW, S.CHECKING):
        items = list(order.items.all())
        not_fit = sum(1 for i in items if i.compat_status == OrderItem.Compat.NOT_FIT)
        to_check = sum(1 for i in items if i.compat_status in (OrderItem.Compat.NEEDS_CHECK, OrderItem.Compat.UNKNOWN)
                       and not i.compat_decided_by_id)
        checks = [
            {"ok": order.delivery_cost is not None and order.delivery_is_final, "required": True,
             "label": "Стоимость доставки зафиксирована", "todo": "Зафиксируйте доставку", "anchor": "delivery"},
            {"ok": not any(i.unit_price is None for i in items), "required": True,
             "label": "У всех позиций есть цена", "todo": "Укажите цену позиций", "anchor": "items"},
            {"ok": not not_fit, "required": True, "label": "Несовместимых позиций нет",
             "todo": f"Несовместимых позиций: {not_fit} — замените или примите решение", "anchor": "items"},
            {"ok": not to_check, "required": False, "label": "Совместимость проверена",
             "todo": f"Проверьте совместимость: {to_check} поз. — по VIN или фото", "anchor": "items"},
        ]
        ready = all(c["ok"] for c in checks if c["required"])
        return {"title": "Проверить и подтвердить", "action": "confirm", "ready": ready, "checks": checks,
                "hint": "Клиент получит предложение и ссылку на оплату." if prepay else
                        "Клиент получит подтверждение, оплата — при получении."}
    mismatch = prepay and order.payment_status == PaymentStatus.PAID and not order.fully_paid
    if mismatch and order.status in (S.CONFIRMED, S.PICKING, S.READY):
        from core.services import format_rub

        return {"title": "Сверить оплату", "action": None, "ready": False, "waiting": False,
                "hint": f"Статус «оплачено», но поступило {format_rub(order.received_amount) or '0 ₽'} "
                        f"из {format_rub(order.payable_amount)}. Сверьте платежи с провайдером — до этого отгрузка закрыта.",
                "checks": [{"ok": False, "required": True, "label": "Поступления сходятся с суммой",
                            "todo": "Поступления не сходятся с суммой заказа", "anchor": "payments"}]}
    if order.status == S.CONFIRMED and not paid_ok:
        hint = f"Предложение действует до {timezone.localtime(order.confirmed_until):%d.%m %H:%M}" \
            if order.confirmed_until else "Ссылка на оплату отправлена клиенту"
        if order.offer_expired:
            hint = "Срок предложения истёк — свяжитесь с клиентом или отмените заказ"
        return {"title": "Ждём оплату от клиента", "action": None, "ready": False, "hint": hint, "waiting": True,
                "checks": [{"ok": False, "required": True, "label": "Заказ оплачен", "todo": "Оплата не поступила",
                            "anchor": "payments"}]}
    if order.status == S.CONFIRMED:
        return {"title": "Собрать заказ", "action": "status", "status": S.PICKING, "button": "Начать комплектацию",
                "ready": True, "checks": [], "hint": "Резерв уже стоит на складе."}
    if order.status == S.PICKING:
        return {"title": "Подготовить к отгрузке", "action": "status", "status": S.READY, "button": "Готов к отгрузке",
                "ready": paid_ok, "checks": [{"ok": paid_ok, "required": True, "label": "Заказ оплачен",
                                              "todo": "Отгрузка — после оплаты", "anchor": "payments"}],
                "hint": "Клиент увидит, что заказ готов."}
    if order.status == S.READY:
        return {"title": "Передать клиенту", "action": "status", "status": S.FULFILLED, "button": "Заказ исполнен",
                "ready": paid_ok, "checks": [{"ok": paid_ok, "required": True, "label": "Заказ оплачен",
                                              "todo": "Отметьте оплату при получении", "anchor": "payments"}],
                "hint": "После исполнения клиенту начислится оборот для накопительной скидки."}
    return None


def take(obj, user):
    """«Взять себе»: назначить ответственным текущего сотрудника. Чужое не перехватывает."""
    field = "manager" if isinstance(obj, Order) else "assignee"
    current = getattr(obj, f"{field}_id")
    if current and current != user.pk:
        return False
    setattr(obj, field, user)
    update = [field]
    if isinstance(obj, Lead) and obj.status == Lead.Status.NEW:
        obj.status = Lead.Status.IN_PROGRESS
        update.append("status")
    obj.save(update_fields=[*update, "updated"])
    return True
