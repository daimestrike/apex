"""Логика гаража: зоны машины, проект тюнинга, прокачка по группам и отправка проекта в корзину."""
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional

from django.urls import reverse
from django.utils import timezone

from cars.selection import CarSelection
from catalog.models import Product, ProductDependency, Publication, SaleMode, Slot
from catalog.services import active_sale_q, car_showcase, compat_for, filter_by_car, storefront_products
from core.services import audit, format_rub
from core.templatetags.apex import km, plural
from crm.models import Lead
from customers.models import GarageCar, ProjectItem
from orders.models import OrderItem, OrderStatus

# Группы прокачки, как в гаражах гоночных игр: каждая — набор зон машины.
GROUPS = [
    ("exterior", "Экстерьер", [Slot.KIT, Slot.BUMPERS, Slot.HOOD, Slot.GRILLE, Slot.AERO]),
    ("lights", "Свет", [Slot.LIGHTS]),
    ("wheels", "Колёса", [Slot.WHEELS]),
    ("sound", "Звук", [Slot.EXHAUST]),
    ("interior", "Салон", [Slot.INTERIOR]),
]

# Точка зоны на изображении кузова (машина смотрит вправо), в процентах от картинки.
HOTSPOTS = {
    Slot.KIT: (48, 70), Slot.BUMPERS: (95, 77), Slot.HOOD: (81, 36), Slot.GRILLE: (98, 58), Slot.AERO: (7, 40),
    Slot.LIGHTS: (93, 46), Slot.WHEELS: (77, 74), Slot.EXHAUST: (4, 77), Slot.INTERIOR: (47, 22),
}

INSTALLED, PROJECT, FREE = "installed", "project", "free"
_CLOSED_LEADS = (Lead.Status.WON, Lead.Status.CLOSED)


def selection_for(car: GarageCar) -> CarSelection:
    body = car.version.body
    return CarSelection(body.model.brand, body.model, body, car.version, garage_car_id=car.pk)


def pick_car(cars, active):
    """Какую машину гаража показать: выбранную в гараже, ту же, что в подборе, или основную."""
    if not cars:
        return None
    if active and active.garage_car_id:
        car = next((c for c in cars if c.pk == active.garage_car_id), None)
        if car:
            return car
    if active and active.is_exact:
        car = next((c for c in cars if c.version_id == active.version.pk), None)
        if car:
            return car
    return cars[0]  # основная машина идёт первой (ordering)


def fits(car: GarageCar, product: Product) -> bool:
    """Деталь можно положить в проект, только если она опубликована и подходит этой машине."""
    if product.publication != Publication.PUBLISHED:
        return False
    return filter_by_car(Product.objects.filter(pk=product.pk), selection_for(car)).exists()


def _max_days(text: str) -> Optional[int]:
    numbers = [int(n) for n in re.findall(r"\d+", text or "")]
    return max(numbers) if numbers else None


@dataclass
class SlotState:
    slot: str
    label: str
    category: object
    count: int
    state: str
    x: Optional[float]  # None — зону на фото не отмечаем, она есть только в меню
    y: Optional[float]


@dataclass
class Project:
    items: List[ProjectItem] = field(default_factory=list)
    total: int = 0
    priced: bool = True  # у всех ли позиций есть цена
    qty: int = 0
    eta_days: Optional[int] = None
    all_in_stock: bool = True
    missing: List[ProductDependency] = field(default_factory=list)  # обязательные детали, которых нет в проекте
    unavailable: List[ProjectItem] = field(default_factory=list)  # сняты с продажи или больше не подходят
    subtotal: int = 0  # без скидок — как «Товары» в корзине
    lines: List[Dict] = field(default_factory=list)  # позиция с ценой по тем же правилам, что и корзина

    @property
    def discount(self):
        return self.subtotal - self.total


def build_project(car: GarageCar, ordered_ids, loyalty_percent=Decimal("0"), rule=None) -> Project:
    """Проект машины. Цены считаются так же, как в корзине (распродажа и накопительная скидка),
    чтобы сумма проекта не менялась после «Перенести в корзину»."""
    from orders.cart import price_product, qty_limit

    project = Project()
    items = list(car.project.select_related("product__category").prefetch_related("product__images"))
    in_project = {i.product_id for i in items}
    for item in items:
        product = item.product
        if not fits(car, product):
            project.unavailable.append(item)
            continue
        project.items.append(item)
        project.qty += item.qty
        priced = price_product(product, loyalty_percent, rule)
        line = {"item": item, "product": product, "priced": priced, "max_qty": qty_limit(product),
                "total": priced.total(item.qty) if priced.unit_price is not None else None,
                "compat": compat_for(product, selection_for(car))}
        if priced.base_price and priced.unit_price is not None and priced.unit_price < priced.base_price:
            line["old_total"] = priced.base_price * item.qty
        project.lines.append(line)
        if priced.unit_price is None:
            project.priced = False
        else:
            project.total += priced.total(item.qty)
            project.subtotal += priced.base_price * item.qty
        if product.sale_mode == SaleMode.ON_ORDER or product.available_qty < item.qty:
            project.all_in_stock = False
            days = _max_days(product.lead_time)
            if days:
                project.eta_days = max(project.eta_days or 0, days)
    deps = ProductDependency.objects.filter(
        product_id__in=[i.product_id for i in project.items], kind=ProductDependency.Kind.REQUIRED
    ).select_related("product", "depends_on")
    project.missing = [d for d in deps if d.depends_on_id not in in_project and d.depends_on_id not in ordered_ids]
    return project


def ordered_product_ids(customer, car: GarageCar) -> set:
    return {i.product_id for i in ordered_items(customer, car) if i.product_id}


def batch_ordered_product_ids(cars: List[GarageCar]) -> Dict[int, set]:
    """Для списка машин — уже заказанные product_id по каждой, одним запросом к заказам."""
    if not cars:
        return {}
    by_pair = {(c.customer_id, c.version_id): c.pk for c in cars}
    ids = {c.pk: set() for c in cars}
    rows = (
        OrderItem.objects.filter(order__customer_id__in={c.customer_id for c in cars},
                                 order__version_id__in={c.version_id for c in cars})
        .exclude(order__status=OrderStatus.CANCELLED)
        .values_list("order__customer_id", "order__version_id", "product_id")
    )
    for customer_id, version_id, product_id in rows:
        if not product_id:
            continue
        car_pk = by_pair.get((customer_id, version_id))
        if car_pk is not None:
            ids[car_pk].add(product_id)
    return ids


def car_has_active_project(car: GarageCar, ordered_ids=None) -> bool:
    if ordered_ids is None:
        ordered_ids = ordered_product_ids(car.customer, car)
    return bool(build_project(car, ordered_ids).items)


def ordered_items(customer, car: GarageCar) -> List[OrderItem]:
    """Детали, заказанные клиентом под кузов этой машины (без отменённых заказов), новые сверху."""
    return list(
        OrderItem.objects.filter(order__customer=customer, order__version=car.version)
        .exclude(order__status=OrderStatus.CANCELLED)
        .select_related("order", "product__category")
        .order_by("-order__created", "id")
    )


@dataclass
class HistoryRow:
    date: date
    title: str
    sub: str
    kind: str  # order | own
    url: str = ""
    status: str = ""
    entry: object = None


def history(car: GarageCar, ordered: List[OrderItem], limit=30) -> List[HistoryRow]:
    """История машины: заказы под неё и записи владельца в одной ленте, новые сверху."""
    rows, orders = [], {}
    for item in ordered:
        orders.setdefault(item.order, []).append(item.name)
    for order, names in orders.items():
        sub = ", ".join(names[:3]) + (f" и ещё {len(names) - 3}" if len(names) > 3 else "")
        rows.append(HistoryRow(timezone.localtime(order.created).date(), f"Заказ {order.number}", sub, "order",
                               reverse("account_order", args=[order.number]), order.get_status_display()))
    for entry in car.log.all():
        sub = " · ".join(filter(None, [km(entry.mileage), entry.note]))
        rows.append(HistoryRow(entry.date, entry.title, sub, "own", entry=entry))
    rows.sort(key=lambda r: (r.date, r.kind == "own"), reverse=True)
    return rows[:limit]


def project_brief(car: GarageCar) -> Dict:
    """Короткая сводка проекта для CRM: актуальные позиции, сумма и отдельно снятые с витрины."""
    project = build_project(car, ordered_product_ids(car.customer, car))
    last = max((i.added for i in car.project.all()), default=None)
    return {
        "items": project.items,
        "stale": project.unavailable,
        "qty": project.qty,
        "total": project.total,
        "priced": project.priced,
        "last": last,
    }


def project_lead(car: GarageCar, phone: str, install=False, comment="", actor=None):
    """Проект машины — менеджеру: открытое обращение по этой машине обновляется, иначе создаётся новое.

    Возвращает (обращение, создано ли)."""
    customer = car.customer
    project = build_project(car, ordered_product_ids(customer, car))
    lines = []
    for item in project.items:
        price = item.product.current_price()
        lines.append(f"— {item.product.name} ({item.product.sku}) · {format_rub(price) if price else 'цена по запросу'}")
    total = format_rub(project.total) + ("" if project.priced else " + позиции по запросу")
    details = [f"{car.year} г." if car.year else "", f"VIN {car.vin}" if car.vin else ""]
    task = "\n".join(filter(None, [
        f"Проект тюнинга из гаража: {car.title}" + (f" ({', '.join(filter(None, details))})" if any(details) else ""),
        *lines,
        f"Итого: {project.qty} {plural(project.qty, 'позиция,позиции,позиций')} на {total}" if lines else "",
        "Нужна установка" if install else "",
        f"Комментарий клиента: {comment}" if comment else "",
    ]))
    kind = Lead.Kind.INSTALL if install else Lead.Kind.SELECTION
    lead = (Lead.objects.filter(garage_car=car).exclude(status__in=_CLOSED_LEADS).order_by("-created").first())
    if lead:
        stamp = timezone.localtime().strftime("%d.%m %H:%M")
        lead.task = f"{lead.task}\n\nОбновление {stamp}:\n{task}"
        lead.phone = phone or lead.phone
        if install:
            lead.kind = kind
        lead.save(update_fields=["task", "phone", "kind", "updated"])
        audit(lead, "project_update", "Клиент отправил обновлённый проект из гаража", actor)
        return lead, False
    lead = Lead.objects.create(
        kind=kind, customer=customer, name=customer.name, phone=phone, email=customer.email, city=customer.city,
        version=car.version, car_text=car.title, garage_car=car, task=task,
        product=project.items[0].product if len(project.items) == 1 else None,
        source_url="Гараж клиента · проект машины",
    )
    audit(lead, "project_lead", "Обращение по проекту из гаража", actor)
    return lead, True


def garage_state(customer, car: GarageCar, tab: str = "") -> Dict:
    """Всё для экрана гаража выбранной машины."""
    selection = selection_for(car)
    showcase = car_showcase(selection, limit=12)

    from customers.services import loyalty_state

    ordered = ordered_items(customer, car)
    ordered_ids = {i.product_id for i in ordered if i.product_id}
    loyalty = loyalty_state(customer)
    project = build_project(car, ordered_ids, loyalty.percent, loyalty.rule)
    project_ids = {i.product_id for i in project.items}
    installed_slots = {i.product.category.slot for i in ordered if i.product_id and i.product.category.slot}
    project_slots = {i.product.category.slot for i in project.items if i.product.category.slot}

    # На реальном фото кузова точки берём из его разметки, на схеме — общие для всех кузовов.
    spots = (car.version.photo_spots or {}) if car.version.photo and not car.photo else HOTSPOTS
    slots, by_slot = [], {}
    for category, count, _ in showcase.categories:
        if not category.slot or category.slot in by_slot:
            continue
        state = INSTALLED if category.slot in installed_slots else PROJECT if category.slot in project_slots else FREE
        x, y = spots.get(category.slot) or (None, None)
        by_slot[category.slot] = SlotState(category.slot, Slot(category.slot).label, category, count, state, x, y)
        slots.append(by_slot[category.slot])

    groups = []
    for key, label, members in GROUPS:
        available = [by_slot[s] for s in members if s in by_slot]
        done = [s for s in available if s.state != FREE]
        groups.append({"key": key, "label": label, "done": len(done), "of": len(available),
                       "pct": round(len(done) * 100 / len(available)) if available else 0})
    filled = sum(1 for s in slots if s.state != FREE)
    menu = [(c, n, by_slot[c.slot].state if c.slot in by_slot else FREE) for c, n, _ in showcase.categories]

    # Раздел тюнинга: категория, распродажа или всё, что подходит машине.
    base = filter_by_car(storefront_products(), selection).prefetch_related("compatibility")
    active_category = next((c for c, _, _ in showcase.categories if c.slug == tab), None)
    if active_category:
        base = base.filter(category=active_category)
    elif tab == "sale":
        base = base.filter(active_sale_q())
    else:
        tab = ""
    shelf = list(base[:24])
    for product in shelf:
        product.compat = compat_for(product, selection)
        product.in_project = product.pk in project_ids
        product.ordered = product.pk in ordered_ids

    return {
        "selection": selection, "showcase": showcase, "slots": slots, "groups": groups, "menu": menu,
        "tune": {"done": filled, "of": len(slots), "pct": round(filled * 100 / len(slots)) if slots else 0},
        "project": project, "ordered": ordered[:5], "ordered_qty": sum(i.qty for i in ordered),
        "ordered_total": sum(i.line_total for i in ordered),
        "shelf": shelf, "tab": tab, "active_category": active_category,
        "active_slot": active_category.slot if active_category else "",
        "history": history(car, ordered),
        "mileage": car.log.exclude(mileage=None).values_list("mileage", flat=True).first(),
        "open_lead": car.leads.exclude(status__in=_CLOSED_LEADS).order_by("-created").first(),
    }
