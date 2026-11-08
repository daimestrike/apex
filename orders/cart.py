"""Корзина и расчёт цен. Сервер всегда пересчитывает цену и доступность сам (FR05)."""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional

from catalog.models import ProductDependency, Publication, SaleMode
from catalog.services import compat_for
from cars.selection import CarSelection
from core.services import DeliveryQuote, percent_of, quote_delivery
from customers.models import DiscountRule
from orders.models import Cart, CartItem

MAX_QTY = 99


def _request_customer(request):
    from customers.services import get_customer

    return get_customer(request)


def get_cart(request, create=False) -> Optional[Cart]:
    cart_id = request.session.get("cart_id")
    cart = Cart.objects.filter(pk=cart_id).first() if cart_id else None
    customer = _request_customer(request)
    if customer is not None and (cart is None or cart.customer_id != customer.pk):
        cart = claim_cart(request, customer)
    if cart is None and create:
        cart = Cart.objects.create(customer=customer)
        request.session["cart_id"] = cart.pk
    return cart


def claim_cart(request, customer):
    """При входе гостевая корзина сливается с корзиной клиента. Без гостевой — восстанавливается его корзина."""
    cart_id = request.session.get("cart_id")
    session_cart = Cart.objects.filter(pk=cart_id).first() if cart_id else None
    if session_cart is not None and session_cart.customer_id not in (None, customer.pk):
        session_cart = None
    target = Cart.objects.filter(customer=customer).order_by("-updated").first()
    if session_cart is not None and (target is None or session_cart.pk == target.pk):
        if session_cart.customer_id != customer.pk:
            session_cart.customer = customer
            session_cart.save(update_fields=["customer", "updated"])
        target = session_cart
    elif session_cart is not None and target is not None:
        _merge_items(target, session_cart)
    if target is not None:
        for extra in Cart.objects.filter(customer=customer).exclude(pk=target.pk):
            _merge_items(target, extra)
        request.session["cart_id"] = target.pk
    return target


def _merge_items(target, source):
    if source.pk == target.pk:
        return
    for item in list(source.items.select_related("product")):
        cap = _qty_cap(item.product)
        existing = target.items.filter(product_id=item.product_id, version_id=item.version_id).first()
        if existing:
            existing.qty = min(existing.qty + item.qty, cap or MAX_QTY)
            if item.price_seen is not None and (existing.price_seen is None or item.price_seen < existing.price_seen):
                existing.price_seen = item.price_seen
            existing.save(update_fields=["qty", "price_seen"])
            item.delete()
        else:
            item.qty = min(item.qty, cap or MAX_QTY)
            item.cart = target
            item.save(update_fields=["qty", "cart"])
    source.delete()


def cart_count(request) -> int:
    cart = get_cart(request)
    if cart is None:
        return 0
    return sum(CartItem.objects.filter(cart=cart).values_list("qty", flat=True))


def _qty_cap(product):
    cap = MAX_QTY
    if product.sale_mode == SaleMode.IN_STOCK:
        cap = min(cap, product.available_qty)
    return cap


def add_item(request, product, qty, version=None):
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        raise ValueError("Укажите количество от 1 до 99")
    if qty < 1:
        raise ValueError("Количество должно быть положительным")
    notice = ""
    cap = _qty_cap(product)
    if product.sale_mode == SaleMode.IN_STOCK and cap < 1:
        raise ValueError("Этого товара сейчас нет в наличии")
    cart = get_cart(request, create=True)
    item = CartItem.objects.filter(cart=cart, product=product, version=version).first()
    already = item.qty if item else 0
    room = (cap or 0) - already
    if product.sale_mode == SaleMode.IN_STOCK and room < 1:
        raise ValueError(f"В корзине уже максимум — {cap} {product.get_unit_display()}")
    if qty > MAX_QTY - already:
        qty = MAX_QTY - already
        notice = f"В корзине не больше {MAX_QTY} {product.get_unit_display()}"
    if cap and qty > room:
        qty = room
        notice = f"Добавили {qty}: в наличии {cap} {product.get_unit_display()}"
    if qty < 1:
        raise ValueError(f"В корзине уже максимум — {MAX_QTY} {product.get_unit_display()}")
    if item is None:
        item = CartItem.objects.create(
            cart=cart, product=product, version=version, qty=qty, price_seen=product.current_price()
        )
    else:
        item.qty = already + qty
        if item.price_seen is None:
            item.price_seen = product.current_price()
        item.save(update_fields=["qty", "price_seen"])
    cart.save(update_fields=["updated"])
    return item, notice


@dataclass
class PricedLine:
    base_price: Optional[int]
    unit_price: Optional[int]
    is_sale: bool
    discount_percent: Decimal

    def total(self, qty):
        return (self.unit_price or 0) * qty


def price_product(product, loyalty_percent: Decimal, rule: Optional[DiscountRule] = None, now=None) -> PricedLine:
    """Цена позиции: распродажа и накопительная скидка по утверждённому правилу сочетания."""
    base = product.price if product.has_price else None
    if base is None:
        return PricedLine(None, None, False, Decimal("0"))
    current = product.current_price(now)
    is_sale = current < base
    pct = loyalty_percent or Decimal("0")
    if pct and rule is not None and rule.excluded_categories.filter(pk=product.category_id).exists():
        pct = Decimal("0")
    if not pct:
        return PricedLine(base, current, is_sale, Decimal("0"))
    combine = rule.combine_mode if rule else DiscountRule.Combine.EXCLUDE_SALE
    loyalty_price = base - percent_of(base, pct)
    if not is_sale:
        unit, applied, sale_used = loyalty_price, pct, False
    elif combine == DiscountRule.Combine.EXCLUDE_SALE:
        unit, applied, sale_used = current, Decimal("0"), True
    elif combine == DiscountRule.Combine.BEST:
        if loyalty_price < current:
            unit, applied, sale_used = loyalty_price, pct, False
        else:
            unit, applied, sale_used = current, Decimal("0"), True
    else:  # STACK
        unit, applied, sale_used = current - percent_of(current, pct), pct, True
    return PricedLine(base, max(unit, 0), sale_used, applied)


@dataclass
class Line:
    item: CartItem
    priced: PricedLine
    compat: Optional[dict]
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    missing: list = field(default_factory=list)
    price_changed: bool = False

    @property
    def product(self):
        return self.item.product

    @property
    def qty(self):
        return self.item.qty

    @property
    def total(self):
        return self.priced.total(self.item.qty)

    @property
    def subtotal(self):
        return (self.priced.base_price or 0) * self.item.qty


@dataclass
class Summary:
    lines: List[Line]
    quote: Optional[DeliveryQuote]
    loyalty_percent: Decimal

    @property
    def items_subtotal(self):
        return sum(line.subtotal for line in self.lines)

    @property
    def items_total(self):
        return sum(line.total for line in self.lines)

    @property
    def discount_total(self):
        return self.items_subtotal - self.items_total

    @property
    def payable_now(self):
        return self.items_total + (self.quote.to_shop if self.quote else 0)

    @property
    def full_cost(self):
        return self.items_total + ((self.quote.cost or 0) if self.quote else 0)

    @property
    def has_blockers(self):
        return any(line.blockers for line in self.lines)

    @property
    def price_changes(self):
        return [line for line in self.lines if line.price_changed]

    @property
    def is_empty(self):
        return not self.lines


def summarize(cart: Optional[Cart], loyalty_percent=Decimal("0"), city=None, method=None) -> Summary:
    rule = DiscountRule.get()
    lines = []
    if cart is not None:
        items = list(cart.items.select_related(
            "product__category", "version__body__model__brand"
        ).prefetch_related(
            "product__compatibility", "product__images", "product__sale_entries",
            "product__dependencies__depends_on__category",
        ))
        in_cart = {item.product_id for item in items}
        for item in items:
            product = item.product
            priced = price_product(product, loyalty_percent, rule)
            selection = None
            if item.version:
                body = item.version.body
                selection = CarSelection(body.model.brand, body.model, body, item.version)
            line = Line(item, priced, compat_for(product, selection) if selection else None)
            if product.publication != Publication.PUBLISHED:
                line.blockers.append("Товар снят с продажи — удалите его из корзины")
            if priced.unit_price is None:
                line.blockers.append("Цена по запросу — оформите запрос расчёта")
            if product.sale_mode == SaleMode.IN_STOCK and item.qty > product.available_qty:
                line.blockers.append(f"Доступно только {product.available_qty} {product.get_unit_display()}")
            if product.sale_mode == SaleMode.ON_ORDER:
                line.warnings.append(f"Под заказ, ориентир срока: {product.lead_time}. Срок подтвердит менеджер.")
            for req in product.requirement_list:
                line.warnings.append(f"Внимание: {req}")
            if line.compat and line.compat["status"] == "not_fit":
                line.blockers.append(f"Не подходит для {item.version.full_name} — уберите из корзины")
            elif line.compat and line.compat["status"] not in ("confirmed", "universal"):
                line.warnings.append("Совместимость с вашей машиной проверит менеджер до оплаты")
            for dep in product.dependencies.all():
                other = dep.depends_on
                if dep.kind != ProductDependency.Kind.REQUIRED or other.pk in in_cart:
                    continue
                if other.publication != Publication.PUBLISHED or not other.category.is_active or not other.has_price:
                    continue
                line.missing.append(dep)
                reason = f" — {dep.reason}" if dep.reason else ""
                line.warnings.append(f"Для установки нужен «{other.name}»{reason}")
            current = product.current_price()
            if item.price_seen is not None and current is not None and current != item.price_seen:
                line.price_changed = True
            lines.append(line)
    quote = None
    if method:
        quote = quote_delivery(city, method, [(line.product, line.qty) for line in lines])
    return Summary(lines, quote, loyalty_percent)


def accept_price_changes(cart: Cart):
    for item in cart.items.select_related("product"):
        item.price_seen = item.product.current_price()
        item.save(update_fields=["price_seen"])
